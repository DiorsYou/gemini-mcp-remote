"""独立异步任务运行、游标读日志与取消测试。"""

from __future__ import annotations

import time
from pathlib import Path

from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import build_context


def test_job_run_logs_and_cancel(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    state_dir = tmp_path / "state"
    ws_dir.mkdir()
    state_dir.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="project",
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
    )
    ctx = build_context(cfg)

    res = ctx.registry.get("job_run").handler(
        {"command": "Write-Output 'hello-from-job'", "wait_ms": 10000},
        ctx,
    )
    assert res["status"] == "completed"
    assert res["exit_code"] == 0
    assert "hello-from-job" in res["stdout"]

    # 游标增量读取不应重复返回旧内容
    tail = ctx.registry.get("job_logs").handler(
        {"job_id": res["job_id"], "cursor": res["stdout_cursor"]},
        ctx,
    )
    assert tail["stdout"] == ""

    # 启动长任务并在途中取消
    long_job = ctx.registry.get("job_run").handler(
        {"command": "Start-Sleep -Seconds 30", "wait_ms": 300},
        ctx,
    )
    assert long_job["status"] in ("starting", "running")
    time.sleep(0.4)
    canceled = ctx.registry.get("job_cancel").handler({"job_id": long_job["job_id"]}, ctx)
    assert canceled["status"] == "canceled"

    jobs_list = ctx.registry.get("job_list").handler({}, ctx)
    ids = [j["job_id"] for j in jobs_list["jobs"]]
    assert res["job_id"] in ids
    assert long_job["job_id"] in ids


def test_job_cmd_utf8_env_redaction_pypath_and_slice_boundary(tmp_path: Path, monkeypatch):
    import json
    from pc_remote.tools.jobs import _read_slice

    ws_dir = tmp_path / "ws"
    state_dir = tmp_path / "state"
    ws_dir.mkdir()
    state_dir.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="project",
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
    )
    ctx = build_context(cfg)

    # 1. cmd.exe 中文 UTF-8 输出 + 自定义 env 脱敏 + PYTHONPATH 不泄漏 pc_remote/src
    monkeypatch.delenv("PYTHONPATH", raising=False)
    cmd_res = ctx.registry.get("job_run").handler(
        {
            "shell": "cmd",
            "command": "echo 你好世界 & if defined PYTHONPATH (echo PYPATH_LEAKED) else (echo PYPATH_CLEAN) & echo TOK=%MY_SECRET_TOKEN%",
            "env": {"MY_SECRET_TOKEN": "s3cr3t-val"},
            "wait_ms": 10000,
        },
        ctx,
    )
    assert cmd_res["status"] == "completed"
    assert cmd_res["exit_code"] == 0
    assert "你好世界" in cmd_res["stdout"]
    assert "PYPATH_CLEAN" in cmd_res["stdout"]
    assert "TOK=s3cr3t-val" in cmd_res["stdout"]

    meta_raw = (state_dir / "jobs" / cmd_res["job_id"] / "meta.json").read_text(encoding="utf-8")
    assert "s3cr3t-val" not in meta_raw
    meta_obj = json.loads(meta_raw)
    assert meta_obj["env"]["MY_SECRET_TOKEN"] == "<redacted>"
    assert meta_obj["runner_pid"] is not None

    # 2. _read_slice 在多字节中文边界截断时绝不能产生 U+FFFD 乱码
    sample_log = tmp_path / "utf8.log"
    original = "中文日志测试" * 20
    sample_log.write_bytes(original.encode("utf-8"))
    rebuilt = ""
    cursor = 0
    while True:
        chunk, next_cur, total = _read_slice(sample_log, cursor, max_bytes=10)
        assert "\ufffd" not in chunk
        rebuilt += chunk
        assert next_cur > cursor or next_cur == total
        cursor = next_cur
        if cursor >= total:
            break
    assert rebuilt == original

    # 3. starting 状态下已死进程应被检测为 unknown_exited
    stuck_dir = state_dir / "jobs" / "job_0_deadbeef"
    stuck_dir.mkdir(parents=True)
    (stuck_dir / "meta.json").write_text(
        json.dumps(
            {
                "job_id": "job_0_deadbeef",
                "status": "starting",
                "exit_code": None,
                "created_at": 1.0,
                "runner_pid": 99999999,
                "child_pid": None,
            }
        ),
        encoding="utf-8",
    )
    stuck_logs = ctx.registry.get("job_logs").handler({"job_id": "job_0_deadbeef"}, ctx)
    assert stuck_logs["status"] == "unknown_exited"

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

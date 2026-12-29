"""CLI 配置自动发现与跨目录执行测试。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pc_remote import cli
from pc_remote.auth import OAuthStore
from pc_remote.security import AuditLogger


def _write_minimal_config(base_dir: Path, state_name: str = "state") -> Path:
    ws = base_dir / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    state = base_dir / state_name
    state.mkdir(parents=True, exist_ok=True)
    cfg_file = base_dir / "config.toml"
    cfg_file.write_text(
        f'listen_host = "127.0.0.1"\n'
        f'listen_port = 18731\n'
        f'public_url = "https://mcp.example.com"\n'
        f'state_dir = "{state.as_posix()}"\n'
        f'access_level = "read"\n'
        f'\n'
        f'[[workspaces]]\n'
        f'name = "ws"\n'
        f'path = "{ws.as_posix()}"\n',
        encoding="utf-8",
    )
    return cfg_file


def test_discover_config_path_priority(tmp_path: Path, monkeypatch):
    repo_dir = tmp_path / "repo"
    cwd_dir = tmp_path / "cwd"
    other_dir = tmp_path / "elsewhere"
    env_dir = tmp_path / "env_cfg"
    explicit_dir = tmp_path / "explicit_cfg"
    for d in (repo_dir, cwd_dir, other_dir, env_dir, explicit_dir):
        d.mkdir()

    repo_cfg = _write_minimal_config(repo_dir)
    cwd_cfg = _write_minimal_config(cwd_dir)
    env_cfg = _write_minimal_config(env_dir)
    explicit_cfg = explicit_dir / "custom.toml"

    monkeypatch.delenv("PC_REMOTE_CONFIG", raising=False)

    # 1. 无参数且当前目录无 config.toml 时，自动回退到仓库根目录
    assert cli.discover_config_path(None, cwd=other_dir, repo_root=repo_dir) == repo_cfg

    # 2. 当前目录存在 config.toml 时优先于仓库根目录
    assert cli.discover_config_path(None, cwd=cwd_dir, repo_root=repo_dir) == cwd_cfg

    # 3. 环境变量 PC_REMOTE_CONFIG 优先于当前目录与仓库根目录
    monkeypatch.setenv("PC_REMOTE_CONFIG", str(env_cfg))
    assert cli.discover_config_path(None, cwd=cwd_dir, repo_root=repo_dir) == env_cfg

    # 4. 显式 --config 优先级最高（即便目标文件暂不存在也直接返回以便快速报错）
    assert cli.discover_config_path(explicit_cfg, cwd=cwd_dir, repo_root=repo_dir) == explicit_cfg

    # 5. 所有候选都不存在时返回 None
    monkeypatch.delenv("PC_REMOTE_CONFIG", raising=False)
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    assert cli.discover_config_path(None, cwd=other_dir, repo_root=empty_repo) is None


def test_cli_pair_revoke_doctor_from_arbitrary_cwd(tmp_path: Path, monkeypatch, capsys):
    repo_dir = tmp_path / "repo"
    elsewhere = tmp_path / "elsewhere"
    repo_dir.mkdir()
    elsewhere.mkdir()
    repo_cfg = _write_minimal_config(repo_dir)

    monkeypatch.delenv("PC_REMOTE_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_REPO_ROOT", repo_dir)
    monkeypatch.chdir(elsewhere)

    # 在无关目录直接执行 `pc-remote pair`（不传 -c），必须写入仓库 state_dir
    assert cli.main(["pair"]) == 0
    out = capsys.readouterr().out
    match = re.search(r"配对码：(\S+)", out)
    assert match is not None
    code = match.group(1)
    assert str(repo_cfg.resolve()) in out
    assert not (elsewhere / "state").exists()

    # 仓库 OAuthStore 必须能校验到该配对码
    store = OAuthStore(repo_dir / "state", AuditLogger(repo_dir / "state" / "audit.jsonl"))
    ok, err = store.consume_pairing_code(code)
    assert ok is True and err == ""

    # 再次生成并在无关目录执行 `pc-remote revoke`，必须清空仓库里的配对码
    assert cli.main(["pair"]) == 0
    out2 = capsys.readouterr().out
    match2 = re.search(r"配对码：(\S+)", out2)
    assert match2 is not None
    code2 = match2.group(1)
    assert store.active_grant_summary()["active_pairing_codes"] == 1

    assert cli.main(["revoke"]) == 0
    revoke_out = capsys.readouterr().out
    assert str(repo_cfg.resolve()) in revoke_out
    assert store.active_grant_summary()["active_pairing_codes"] == 0
    ok2, _ = store.consume_pairing_code(code2)
    assert ok2 is False

    # 在无关目录执行 `pc-remote doctor`，输出必须为合法 JSON 且读取到仓库工作区
    assert cli.main(["doctor"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["workspaces"][0]["name"] == "ws"
    assert doc["job_survival_mode"] == "create_no_window"


def test_cli_init_fallback_template_and_utf8_stdio_and_audit_tail(tmp_path: Path, monkeypatch):
    import io
    from pc_remote.config import load_config
    from pc_remote.tools.system import _recent_audit_compact

    # 1. 非可编辑安装（_REPO_ROOT 不含 config.example.toml）时 init 必须回退到内嵌安全模板
    empty_repo = tmp_path / "no_example_repo"
    target_dir = tmp_path / "fresh_init"
    empty_repo.mkdir()
    monkeypatch.setattr(cli, "_REPO_ROOT", empty_repo)
    assert cli.main(["init", "--dir", str(target_dir)]) == 0
    cfg_file = target_dir / "config.toml"
    assert cfg_file.is_file()
    raw_toml = cfg_file.read_text(encoding="utf-8")
    assert 'access_level = "read"' in raw_toml
    assert "desktop_allow_screen_fallback" not in raw_toml
    # 确认 [[workspaces]] 在末尾，所有顶层字段均可被 tomllib / load_config 正确解析
    loaded = load_config(cfg_file)
    assert loaded.access_level == "read"
    assert loaded.plugins_dir == (target_dir / "plugins").resolve()
    assert ".env" in loaded.denied_globs
    assert len(loaded.workspaces) == 1 and loaded.workspaces[0].name == "demo"

    # 2. _configure_utf8_stdio 可将 cp1252 TextIOWrapper 安全切换为 UTF-8，避免英文 Windows 崩溃
    buf = io.BytesIO()
    cp1252_stream = io.TextIOWrapper(buf, encoding="cp1252")
    monkeypatch.setattr(cli.sys, "stdout", cp1252_stream)
    cli._configure_utf8_stdio()
    cp1252_stream.write("一次性配对码")
    cp1252_stream.flush()
    assert "一次性配对码" in buf.getvalue().decode("utf-8")

    # 3. _recent_audit_compact 对超过 64KiB 的 audit.jsonl 尾部读取只取最新条目
    big_log = tmp_path / "audit.jsonl"
    lines = [json.dumps({"ts": i, "event": f"evt_{i}", "pad": "x" * 120}) for i in range(700)]
    big_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    recent = _recent_audit_compact(big_log, limit=5)
    assert len(recent) == 5
    assert recent[0]["event"] == "evt_699"

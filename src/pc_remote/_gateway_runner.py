"""静默网关启动器：配合 pythonw.exe 无黑框后台运行，并将 stdout/stderr 重定向至 state/gateway.log。"""

from __future__ import annotations

import sys
from pathlib import Path

_MAX_LOG_BYTES = 5 * 1024 * 1024  # 超过 5 MB 时在启动前轮转一份 .1 备份


def _rotate_if_large(log_path: Path, max_bytes: int = _MAX_LOG_BYTES) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            backup = log_path.with_name(f"{log_path.name}.1")
            if backup.exists():
                backup.unlink()
            log_path.replace(backup)
    except OSError:
        pass


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    log_path = root / "state" / "gateway.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_if_large(log_path)
    log_file = log_path.open("a", encoding="utf-8", buffering=1)
    # pythonw.exe 下 stdout/stderr 为 None，会导致 uvicorn 颜色检测崩溃
    sys.stdout = log_file
    sys.stderr = log_file

    cfg_args = sys.argv[1:] if len(sys.argv) > 1 else ["--config", str(root / "config.toml")]
    from pc_remote.cli import main as cli_main

    try:
        return int(cli_main(["serve", *cfg_args]))
    finally:
        log_file.flush()
        log_file.close()


if __name__ == "__main__":
    raise SystemExit(main())

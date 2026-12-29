"""独立后台任务包装器：脱离网关生命周期运行命令，并将 stdout/stderr 与状态落盘。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 2
    job_dir = Path(argv[1])
    meta_path = job_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    command = str(meta["command"])
    cwd = str(meta["cwd"])
    shell = str(meta.get("shell", "powershell"))
    out_path = job_dir / "stdout.log"
    err_path = job_dir / "stderr.log"

    if shell == "cmd":
        cmd = ["cmd.exe", "/d", "/c", command]
    elif shell == "powershell":
        # 强制 PowerShell 按 UTF-8 输出，减少中文乱码
        wrapped = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; " + command
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped]
    else:
        raise ValueError(f"Unsupported shell: {shell}")

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    for k, v in (meta.get("env") or {}).items():
        env[str(k)] = str(v)

    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    with out_path.open("ab") as fout, err_path.open("ab") as ferr:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=fout,
            stderr=ferr,
            env=env,
            creationflags=creationflags,
        )
        meta["child_pid"] = proc.pid
        meta["status"] = "running"
        meta["started_at"] = time.time()
        _write_json_atomic(meta_path, meta)
        exit_code = proc.wait()

    # 若外部取消任务，meta 中可能已被标记 canceled，不强行覆盖成 failed
    latest = json.loads(meta_path.read_text(encoding="utf-8"))
    if latest.get("status") != "canceled":
        latest["status"] = "completed" if exit_code == 0 else "failed"
    latest["exit_code"] = exit_code
    latest["finished_at"] = time.time()
    _write_json_atomic(meta_path, latest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

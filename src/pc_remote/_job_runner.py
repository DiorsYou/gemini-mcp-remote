"""独立后台任务包装器：脱离网关生命周期运行命令，并将 stdout/stderr 与状态落盘。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _write_json_atomic(path: Path, payload: dict) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".meta-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict:
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, json.JSONDecodeError):
            if attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))
    return {}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 2
    job_dir = Path(argv[1])
    meta_path = job_dir / "meta.json"
    meta = _read_json(meta_path)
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
    # 恢复父进程原本的 PYTHONPATH，防止将 pc_remote 的 src/site-packages 泄漏给用户的子命令
    if env.pop("_PC_REMOTE_ORIG_PYTHONPATH_UNSET", None) == "1":
        env.pop("PYTHONPATH", None)
    elif "_PC_REMOTE_ORIG_PYTHONPATH" in env:
        env["PYTHONPATH"] = env.pop("_PC_REMOTE_ORIG_PYTHONPATH")

    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    raw_user_env = meta.get("env") if isinstance(meta.get("env"), dict) else {}
    for k, v in raw_user_env.items():
        env[str(k)] = str(v)

    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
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
            latest = _read_json(meta_path)
            latest["runner_pid"] = os.getpid()
            latest["child_pid"] = proc.pid
            # 启动后立即脱敏 env 值，避免敏感环境变量长期残留在 meta.json
            latest["env"] = {str(k): "<redacted>" for k in raw_user_env}
            if latest.get("status") != "canceled":
                latest["status"] = "running"
            latest["started_at"] = time.time()
            _write_json_atomic(meta_path, latest)
            exit_code = proc.wait()
    except Exception as exc:
        try:
            with err_path.open("ab") as ferr:
                ferr.write(f"[job_runner error] {exc}\n".encode("utf-8", errors="replace"))
        except OSError:
            pass
        latest = _read_json(meta_path)
        latest["runner_pid"] = os.getpid()
        latest["env"] = {str(k): "<redacted>" for k in raw_user_env}
        if latest.get("status") != "canceled":
            latest["status"] = "failed"
        latest["exit_code"] = -1
        latest["finished_at"] = time.time()
        _write_json_atomic(meta_path, latest)
        return 1

    # 若外部取消任务，meta 中可能已被标记 canceled，不强行覆盖成 failed
    latest = _read_json(meta_path)
    latest["runner_pid"] = os.getpid()
    if latest.get("status") != "canceled":
        latest["status"] = "completed" if exit_code == 0 else "failed"
    latest["exit_code"] = exit_code
    latest["finished_at"] = time.time()
    _write_json_atomic(meta_path, latest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

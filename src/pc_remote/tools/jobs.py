"""异步持久化长任务管理：命令脱离 HTTP 请求独立运行，断线/重启仍可查日志与退出码。"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..security import atomic_write_json, read_json_or_default, safe_resolve_in_workspace
from . import AppContext, ToolDef, ToolError, ToolRegistry

_STARTING_GRACE_SEC = 5.0

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetOEMCP.argtypes = []
    _kernel32.GetOEMCP.restype = wintypes.UINT


def _windows_oem_encoding() -> str:
    if os.name == "nt":
        cp = int(_kernel32.GetOEMCP() or 0)
        if cp == 936:
            return "gb18030"
        if cp > 0:
            return f"cp{cp}"
    return "utf-8"


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            ok = _kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and code.value == STILL_ACTIVE)
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _trim_incomplete_utf8(chunk: bytes) -> bytes:
    """裁掉末尾被 max_bytes 截断的不完整 UTF-8 多字节序列，防止中文字符跨分片乱码。"""
    n = len(chunk)
    if n == 0:
        return chunk
    for back in range(1, min(4, n) + 1):
        b = chunk[n - back]
        if (b & 0x80) == 0:
            return chunk
        if (b & 0xC0) == 0xC0:
            if (b & 0xE0) == 0xC0:
                expected = 2
            elif (b & 0xF0) == 0xE0:
                expected = 3
            elif (b & 0xF8) == 0xF0:
                expected = 4
            else:
                return chunk
            if back < expected:
                return chunk[: n - back]
            return chunk
    return chunk


def _read_slice(path: Path, cursor: int, max_bytes: int) -> tuple[str, int, int]:
    if not path.exists():
        return "", cursor, 0
    size = path.stat().st_size
    start = max(0, min(cursor, size))
    with path.open("rb") as fh:
        fh.seek(start)
        chunk = fh.read(max_bytes)
    if start + len(chunk) < size:
        trimmed = _trim_incomplete_utf8(chunk)
        if trimmed:
            try:
                return trimmed.decode("utf-8"), start + len(trimmed), size
            except UnicodeDecodeError:
                pass
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        # Windows cmd.exe 在 CREATE_NO_WINDOW 无控制台模式下会按系统 OEM 编码输出
        oem_enc = _windows_oem_encoding()
        try:
            text = chunk.decode(oem_enc)
        except (LookupError, UnicodeDecodeError):
            try:
                text = chunk.decode("gb18030")
            except UnicodeDecodeError:
                text = chunk.decode("utf-8", errors="replace")
    return text, start + len(chunk), size


class JobManager:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.jobs_dir = config.state_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen[Any]] = {}

    def _reap_procs(self) -> None:
        with self._lock:
            done = [jid for jid, p in self._procs.items() if p.poll() is not None]
            for jid in done:
                self._procs.pop(jid, None)

    def _meta_path(self, job_id: str) -> Path:
        if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id or job_id == ".":
            raise ToolError("E_INVALID_ARGUMENT", f"非法 job_id: {job_id!r}")
        return self.jobs_dir / job_id / "meta.json"

    def _load_meta(self, job_id: str) -> dict[str, Any]:
        self._reap_procs()
        mp = self._meta_path(job_id)
        if not mp.is_file():
            raise ToolError("E_NOT_FOUND", f"任务不存在：{job_id}")
        meta = read_json_or_default(mp, None)
        if not isinstance(meta, dict):
            raise ToolError("E_CORRUPT_STATE", f"任务元数据损坏：{job_id}")
        status = meta.get("status")
        if status in ("running", "starting"):
            with self._lock:
                tracked = self._procs.get(job_id)
                tracked_alive = tracked is not None and tracked.poll() is None
            alive = tracked_alive or _pid_alive(meta.get("child_pid")) or _pid_alive(meta.get("runner_pid"))
            past_grace = (
                status == "running"
                or meta.get("runner_pid") is not None
                or tracked is not None
                or (time.time() - float(meta.get("created_at") or 0.0)) > _STARTING_GRACE_SEC
            )
            if not alive and past_grace and meta.get("exit_code") is None:
                # 二次读取，避免与 _job_runner 正常收尾写盘发生竞态
                latest = read_json_or_default(mp, None)
                if isinstance(latest, dict):
                    meta = latest
                if meta.get("status") in ("running", "starting") and meta.get("exit_code") is None:
                    meta["status"] = "unknown_exited"
                    meta["finished_at"] = meta.get("finished_at") or time.time()
                    try:
                        atomic_write_json(mp, meta)
                    except OSError:
                        pass
        return meta

    def _prune_old(self) -> None:
        dirs = [d for d in self.jobs_dir.iterdir() if d.is_dir() and (d / "meta.json").is_file()]
        if len(dirs) <= self.config.job_retention_count:
            return
        def _mtime(d: Path) -> float:
            try:
                return (d / "meta.json").stat().st_mtime
            except OSError:
                return 0.0
        dirs.sort(key=_mtime)
        for old in dirs[: len(dirs) - self.config.job_retention_count]:
            meta = read_json_or_default(old / "meta.json", {})
            if meta.get("status") not in ("running", "starting"):
                shutil.rmtree(old, ignore_errors=True)

    def start(
        self,
        *,
        command: str,
        cwd: Path,
        workspace_name: str,
        shell: str = "powershell",
        env: dict[str, str] | None = None,
        wait_ms: int = 5000,
    ) -> dict[str, Any]:
        if shell not in ("powershell", "cmd"):
            raise ToolError("E_INVALID_ARGUMENT", "shell 仅支持 powershell 或 cmd")
        self._reap_procs()
        job_id = f"job_{int(time.time())}_{secrets.token_hex(4)}"
        job_dir = self.jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {
            "job_id": job_id,
            "workspace": workspace_name,
            "command": command,
            "cwd": str(cwd),
            "shell": shell,
            "env": env or {},
            "status": "starting",
            "exit_code": None,
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "runner_pid": None,
            "child_pid": None,
        }
        atomic_write_json(job_dir / "meta.json", meta)

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "cwd": str(cwd),
        }
        if os.name == "nt":
            # Windows 下 DETACHED_PROCESS 与 CREATE_NO_WINDOW 互斥，前者会导致后者失效而弹黑框
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            CREATE_NO_WINDOW = 0x08000000
            popen_kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True

        env_proc = os.environ.copy()
        orig_pypath = env_proc.get("PYTHONPATH")
        if orig_pypath is None:
            env_proc["_PC_REMOTE_ORIG_PYTHONPATH_UNSET"] = "1"
            env_proc.pop("_PC_REMOTE_ORIG_PYTHONPATH", None)
        else:
            env_proc["_PC_REMOTE_ORIG_PYTHONPATH"] = orig_pypath
            env_proc.pop("_PC_REMOTE_ORIG_PYTHONPATH_UNSET", None)
        src_dir = str(Path(__file__).resolve().parents[2])
        env_proc["PYTHONPATH"] = src_dir + (os.pathsep + orig_pypath if orig_pypath else "")
        popen_kwargs["env"] = env_proc

        proc = subprocess.Popen([sys.executable, "-m", "pc_remote._job_runner", str(job_dir)], **popen_kwargs)
        with self._lock:
            self._procs[job_id] = proc

        deadline = time.time() + max(0, min(wait_ms, 60_000)) / 1000.0
        while time.time() < deadline:
            cur = self._load_meta(job_id)
            if cur.get("status") not in ("starting", "running"):
                break
            time.sleep(0.1)

        # 若任务已结束则尽量立即回收 Popen 句柄，避免 ResourceWarning
        if proc.poll() is None:
            cur = self._load_meta(job_id)
            if cur.get("status") not in ("starting", "running"):
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        self._reap_procs()
        self._prune_old()
        return self.logs(job_id, cursor=0, max_bytes=16384)

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        items = []
        for d in self.jobs_dir.iterdir():
            if d.is_dir() and (d / "meta.json").is_file():
                try:
                    m = self._load_meta(d.name)
                    items.append(
                        {
                            "job_id": m["job_id"],
                            "workspace": m.get("workspace"),
                            "command": str(m.get("command", ""))[:160],
                            "status": m.get("status"),
                            "exit_code": m.get("exit_code"),
                            "created_at": m.get("created_at"),
                            "finished_at": m.get("finished_at"),
                        }
                    )
                except ToolError:
                    continue
        items.sort(key=lambda x: float(x.get("created_at") or 0), reverse=True)
        return items[: max(1, min(limit, 100))]

    def logs(self, job_id: str, cursor: int = 0, stderr_cursor: int = 0, max_bytes: int = 32768) -> dict[str, Any]:
        meta = self._load_meta(job_id)
        job_dir = self.jobs_dir / job_id
        cap = max(256, min(max_bytes, 131072))
        stdout_text, next_out, total_out = _read_slice(job_dir / "stdout.log", cursor, cap)
        stderr_text, next_err, total_err = _read_slice(job_dir / "stderr.log", stderr_cursor, cap)
        return {
            "ok": True,
            "job_id": job_id,
            "status": meta.get("status"),
            "exit_code": meta.get("exit_code"),
            "workspace": meta.get("workspace"),
            "command": meta.get("command"),
            "cwd": meta.get("cwd"),
            "stdout": stdout_text,
            "stdout_cursor": next_out,
            "stdout_total": total_out,
            "stderr": stderr_text,
            "stderr_cursor": next_err,
            "stderr_total": total_err,
            "has_more": next_out < total_out or next_err < total_err,
        }

    def cancel(self, job_id: str) -> dict[str, Any]:
        meta = self._load_meta(job_id)
        with self._lock:
            tracked = self._procs.get(job_id)
        # 先落盘 canceled，防止杀掉子进程唤醒 _job_runner 后竞态覆盖为 failed
        meta["status"] = "canceled"
        meta["finished_at"] = time.time()
        atomic_write_json(self._meta_path(job_id), meta)

        pids: list[int] = []
        for candidate in (meta.get("child_pid"), meta.get("runner_pid"), tracked.pid if tracked is not None else None):
            if candidate and int(candidate) not in pids:
                pids.append(int(candidate))

        killed = False
        for pid in pids:
            if not _pid_alive(pid):
                continue
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                    creationflags=0x08000000,
                )
            else:
                import signal

                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
            killed = True

        if tracked is not None:
            try:
                tracked.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            self._reap_procs()
        return {"ok": True, "job_id": job_id, "status": "canceled", "killed": killed}


def register_tools(registry: ToolRegistry) -> None:
    def job_run(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        ws = ctx.workspaces.resolve_workspace(args.get("workspace"), host=str(args.get("host") or "local"))
        rel_cwd = str(args.get("cwd") or ".")
        try:
            cwd_path, _ = safe_resolve_in_workspace(ws.path, rel_cwd)
        except PermissionError as exc:
            raise ToolError("E_PERMISSION", str(exc)) from exc
        if not cwd_path.is_dir():
            raise ToolError("E_NOT_FOUND", f"工作目录不存在：{rel_cwd}")
        command = str(args.get("command") or "").strip()
        if not command:
            raise ToolError("E_INVALID_ARGUMENT", "command 不能为空")
        shell = str(args.get("shell") or "powershell")
        wait_ms = int(args.get("wait_ms") if args.get("wait_ms") is not None else 5000)
        env = args.get("env") if isinstance(args.get("env"), dict) else None
        ctx.audit.log("job_started", workspace=ws.name, shell=shell, command=command[:200])
        return ctx.jobs.start(
            command=command,
            cwd=cwd_path,
            workspace_name=ws.name,
            shell=shell,
            env={str(k): str(v) for k, v in (env or {}).items()},
            wait_ms=wait_ms,
        )

    def job_list(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        return {"ok": True, "jobs": ctx.jobs.list_jobs(int(args.get("limit") or 30))}

    def job_logs(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        return ctx.jobs.logs(
            str(args.get("job_id") or ""),
            cursor=int(args.get("cursor") or 0),
            stderr_cursor=int(args.get("stderr_cursor") or 0),
            max_bytes=int(args.get("max_bytes") or 32768),
        )

    def job_cancel(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        job_id = str(args.get("job_id") or "")
        ctx.audit.log("job_canceled", job_id=job_id)
        return ctx.jobs.cancel(job_id)

    registry.register(
        ToolDef(
            name="job_run",
            description="在工作区内启动独立后台命令（PowerShell/cmd），脱离请求存活；超时未完成则返回 job_id 供继续查询日志。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "cwd": {"type": "string", "description": "相对工作区子目录，默认 ."},
                    "command": {"type": "string"},
                    "shell": {"type": "string", "enum": ["powershell", "cmd"]},
                    "wait_ms": {"type": "integer", "description": "同步等待毫秒数（默认 5000，上限 60000）。"},
                    "env": {"type": "object"},
                },
                "required": ["command"],
            },
            min_access="project",
            handler=job_run,
            category="jobs",
        )
    )
    registry.register(
        ToolDef(
            name="job_list",
            description="列出最近运行或已结束的后台任务。",
            input_schema={"type": "object", "properties": {"limit": {"type": "integer"}}},
            min_access="project",
            handler=job_list,
            category="jobs",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="job_logs",
            description="按字节游标增量读取后台任务 stdout/stderr 日志与退出码。",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "cursor": {"type": "integer"},
                    "stderr_cursor": {"type": "integer"},
                    "max_bytes": {"type": "integer"},
                },
                "required": ["job_id"],
            },
            min_access="project",
            handler=job_logs,
            category="jobs",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="job_cancel",
            description="终止指定后台任务进程树。",
            input_schema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
            min_access="project",
            handler=job_cancel,
            category="jobs",
        )
    )

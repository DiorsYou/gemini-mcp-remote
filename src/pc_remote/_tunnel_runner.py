"""静默 Cloudflare 固定隧道启动器：无黑框保活、自动继承系统代理、IPv4 优先防断连风暴。"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import time
import winreg
from pathlib import Path

_MAX_LOG_BYTES = 10 * 1024 * 1024  # 超过 10 MB 时在重启前轮转一份 .1 备份
_INITIAL_BACKOFF_SEC = 2.0
_MAX_BACKOFF_SEC = 15.0
_STABLE_RESET_SEC = 60.0


def _rotate_if_large(log_path: Path, max_bytes: int = _MAX_LOG_BYTES) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            backup = log_path.with_name(f"{log_path.name}.1")
            if backup.exists():
                backup.unlink()
            log_path.replace(backup)
    except OSError:
        pass


def _parse_windows_proxy_server(raw: str) -> str | None:
    """解析 Windows Internet Settings ProxyServer（兼容单地址与 http=...;https=... 分协议格式）。"""
    text = (raw or "").strip()
    if not text:
        return None
    if "=" in text or ";" in text:
        mapping: dict[str, str] = {}
        for part in text.split(";"):
            item = part.strip()
            if not item or "=" not in item:
                continue
            scheme, val = item.split("=", 1)
            k = scheme.strip().lower()
            v = val.strip()
            if k and v:
                mapping[k] = v
        for key in ("https", "http"):
            if key in mapping:
                chosen = mapping[key]
                return chosen if "://" in chosen else f"http://{chosen}"
        if "socks" in mapping:
            chosen = mapping["socks"]
            return chosen if "://" in chosen else f"socks5://{chosen}"
        return None
    return text if "://" in text else f"http://{text}"


def _windows_system_proxy() -> str | None:
    if os.environ.get("HTTPS_PROXY"):
        return os.environ["HTTPS_PROXY"]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            if int(enabled) == 1 and server:
                return _parse_windows_proxy_server(str(server))
    except OSError:
        return None
    return None


def _create_kill_on_close_job() -> int | None:
    """在 Windows 上创建 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE，避免停止计划任务时遗留孤儿 cloudflared。"""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            ctypes.c_void_p(job),
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return int(job)
    except Exception:
        return None


def _assign_process_to_job(job: int | None, proc: subprocess.Popen[bytes]) -> None:
    if not job or os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = getattr(proc, "_handle", None)
        if handle:
            kernel32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(handle)))
    except Exception:
        pass


def _find_cloudflared(root: Path) -> Path | None:
    local_exe = root / "bin" / "cloudflared.exe"
    if local_exe.is_file():
        return local_exe
    found = shutil.which("cloudflared")
    return Path(found) if found else None


def _build_cloudflared_cmd(cf_exe: Path, token_file: Path) -> list[str]:
    protocol = os.environ.get("PC_REMOTE_CF_PROTOCOL", "http2").strip() or "http2"
    edge_ip_version = os.environ.get("PC_REMOTE_CF_EDGE_IP_VERSION", "4").strip() or "4"
    cmd = [str(cf_exe), "tunnel", "--no-autoupdate"]
    if protocol != "auto":
        cmd.extend(["--protocol", protocol])
    if edge_ip_version in ("4", "6", "auto"):
        cmd.extend(["--edge-ip-version", edge_ip_version])
    cmd.extend(["--grace-period", "10s", "run", "--token-file", str(token_file)])
    return cmd


def _normalize_token_file(token_file: Path) -> bool:
    """校验 token 文件非空；若开头带 UTF-8 BOM（Notepad/PS5.1 常见），就地去除 BOM 以兼容 cloudflared --token-file。"""
    if not token_file.is_file():
        return False
    raw = token_file.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        cleaned = raw[3:]
        tmp = token_file.with_name(f".{token_file.name}.tmp")
        try:
            tmp.write_bytes(cleaned)
            os.replace(tmp, token_file)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        raw = cleaned
    return bool(raw.decode("utf-8", errors="replace").strip())


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    token_file = root / "state" / "cf-tunnel-token.txt"
    cf_exe = _find_cloudflared(root)
    log_file = root / "state" / "tunnel.log"

    if cf_exe is None or not _normalize_token_file(token_file):
        return 1

    stop_requested = False
    active_proc: subprocess.Popen[bytes] | None = None

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        if active_proc is not None and active_proc.poll() is None:
            try:
                active_proc.terminate()
            except OSError:
                pass

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_stop)
            except Exception:
                pass

    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    job_handle = _create_kill_on_close_job()
    backoff = _INITIAL_BACKOFF_SEC
    log_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        while not stop_requested:
            _rotate_if_large(log_file)
            env = os.environ.copy()
            proxy = _windows_system_proxy()
            if proxy:
                env["HTTPS_PROXY"] = proxy
                env["HTTP_PROXY"] = proxy
                env["NO_PROXY"] = "127.0.0.1,localhost,::1"
            else:
                env.pop("HTTPS_PROXY", None)
                env.pop("HTTP_PROXY", None)

            cmd = _build_cloudflared_cmd(cf_exe, token_file)
            started_at = time.monotonic()
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

            with log_file.open("ab") as lf:
                lf.write(
                    f"[tunnel-runner] {ts} starting cloudflared "
                    f"(protocol={os.environ.get('PC_REMOTE_CF_PROTOCOL', 'http2')}, "
                    f"edge_ip_version={os.environ.get('PC_REMOTE_CF_EDGE_IP_VERSION', '4')}, "
                    f"proxy={'on' if proxy else 'direct'})\n".encode("utf-8")
                )
                lf.flush()
                active_proc = subprocess.Popen(
                    cmd,
                    cwd=str(root),
                    env=env,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
                _assign_process_to_job(job_handle, active_proc)
                exit_code = int(active_proc.wait())
                active_proc = None

                if stop_requested:
                    return 0

                elapsed = time.monotonic() - started_at
                if elapsed >= _STABLE_RESET_SEC:
                    backoff = _INITIAL_BACKOFF_SEC
                end_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                lf.write(
                    f"[tunnel-runner] {end_ts} cloudflared exited (code={exit_code}, alive={elapsed:.1f}s); "
                    f"restarting in {backoff:.0f}s\n".encode("utf-8")
                )
                lf.flush()

            # 分段休眠以便收到停止信号时快速退出
            sleep_end = time.monotonic() + backoff
            while not stop_requested and time.monotonic() < sleep_end:
                time.sleep(0.25)
            backoff = min(_MAX_BACKOFF_SEC, backoff * 2.0)
        return 0
    finally:
        if active_proc is not None and active_proc.poll() is None:
            try:
                active_proc.terminate()
            except OSError:
                pass
        if job_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())

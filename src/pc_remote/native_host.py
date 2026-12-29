"""Chrome Native Messaging 宿主进程：纯 Python 转发 Chrome 扩展 stdio <-> 本地网关受鉴权回环 TCP。"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
from pathlib import Path

from .config import is_loopback_host

_MAX_AUTH_LINE_BYTES = 65536
_MAX_MSG_LINE_BYTES = 8 * 1024 * 1024


def _set_binary_stdio() -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)


def _read_native_message() -> dict | None:
    raw_len = sys.stdin.buffer.read(4)
    if len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > 8 * 1024 * 1024:
        return None
    body = sys.stdin.buffer.read(msg_len)
    if len(body) < msg_len:
        return None
    return json.loads(body.decode("utf-8"))


_stdout_lock = threading.Lock()


def _write_native_message(payload: dict) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = struct.pack("<I", len(encoded))
    with _stdout_lock:
        sys.stdout.buffer.write(header)
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()


def _resolve_state_dir() -> Path:
    if len(sys.argv) >= 2 and sys.argv[1].strip():
        return Path(sys.argv[1]).expanduser().resolve()
    env_dir = os.environ.get("PC_REMOTE_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    # 默认回退到仓库根目录 state-dir.txt
    marker = Path(__file__).resolve().parents[2] / "state-dir.txt"
    if marker.is_file():
        return Path(marker.read_text(encoding="utf-8").strip()).resolve()
    return Path(__file__).resolve().parents[2] / "state"


def _connect_bridge(state_dir: Path) -> socket.socket | None:
    info_file = state_dir / "browser_bridge.json"
    if not info_file.is_file():
        return None
    info = json.loads(info_file.read_text(encoding="utf-8"))
    if not isinstance(info, dict):
        return None
    host = str(info.get("host") or "").strip()
    token = str(info.get("token") or "")
    port = int(info["port"])
    if not is_loopback_host(host) or not (1 <= port <= 65535) or not token:
        return None
    sock = socket.create_connection((host, port), timeout=5.0)
    try:
        sock.settimeout(5.0)
        auth_line = json.dumps({"type": "auth", "token": token}) + "\n"
        sock.sendall(auth_line.encode("utf-8"))
        with sock.makefile("rb") as rfile:
            reply = rfile.readline(_MAX_AUTH_LINE_BYTES)
        if not reply or (len(reply) >= _MAX_AUTH_LINE_BYTES and not reply.endswith(b"\n")):
            sock.close()
            return None
        reply_obj = json.loads(reply.decode("utf-8"))
        if not isinstance(reply_obj, dict) or reply_obj.get("type") != "auth_ok":
            sock.close()
            return None
        sock.settimeout(None)
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def main() -> int:
    _set_binary_stdio()
    state_dir = _resolve_state_dir()
    stop_evt = threading.Event()
    sock_lock = threading.Lock()
    sock_box: list[socket.socket | None] = [None]

    def _get_sock() -> socket.socket | None:
        with sock_lock:
            return sock_box[0]

    def _set_sock(new_sock: socket.socket | None) -> None:
        with sock_lock:
            sock_box[0] = new_sock

    def _close_sock(target: socket.socket | None = None) -> None:
        with sock_lock:
            cur = sock_box[0]
            if target is not None and cur is not target:
                s = target
            else:
                s = cur
                sock_box[0] = None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    def tcp_to_chrome() -> None:
        while not stop_evt.is_set():
            sock = _get_sock()
            if sock is None:
                try:
                    sock = _connect_bridge(state_dir)
                except (OSError, ValueError, KeyError, TypeError):
                    sock = None
                if sock is None:
                    stop_evt.wait(1.0)
                    continue
                _set_sock(sock)
            try:
                with sock.makefile("rb") as rf:
                    while not stop_evt.is_set():
                        line = rf.readline(_MAX_MSG_LINE_BYTES)
                        if not line:
                            break
                        if len(line) >= _MAX_MSG_LINE_BYTES and not line.endswith(b"\n"):
                            break
                        msg = json.loads(line.decode("utf-8"))
                        if isinstance(msg, dict):
                            _write_native_message(msg)
            except (OSError, ValueError, UnicodeDecodeError):
                pass
            finally:
                _close_sock(sock)
                if not stop_evt.is_set():
                    stop_evt.wait(0.5)

    worker = threading.Thread(target=tcp_to_chrome, daemon=True)
    worker.start()

    try:
        while True:
            msg = _read_native_message()
            if msg is None:
                break
            sock = _get_sock()
            if sock is None:
                continue
            try:
                sock.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                _close_sock(sock)
    finally:
        stop_evt.set()
        _close_sock()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""安全原语：SHA-256 校验、令牌摘要、路径沙箱、敏感文件过滤与审计日志。"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import is_path_within

_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_WIN_RESERVED_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def generate_pairing_code(groups: int = 3, group_len: int = 4) -> str:
    """生成易读的高熵一次性配对码（去除易混淆字符 0/O/1/I），约 60 bit 熵。"""
    parts = ["".join(secrets.choice(_PAIR_ALPHABET) for _ in range(group_len)) for _ in range(groups)]
    return "-".join(parts)


def normalize_pairing_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch in _PAIR_ALPHABET)


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace 原子落盘，避免中途崩溃损坏文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(target: Path, payload: Any) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(target, encoded)


def read_json_or_default(target: Path, default: Any) -> Any:
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _validate_path_segments(segments: list[str]) -> None:
    """拦截 Windows 保留设备名、NTFS 备用数据流（:）及尾部点/空白等绕过手段。"""
    for seg in segments:
        if not seg or seg in (".", ".."):
            continue
        if ":" in seg:
            raise PermissionError(f"非法路径成分（禁止包含冒号/NTFS 数据流）：{seg}")
        if seg.endswith(".") or seg != seg.rstrip(" \t"):
            raise PermissionError(f"非法路径成分（禁止尾部点或空白）：{seg}")
        stem = seg.split(".", 1)[0].strip().lower()
        if stem in _WIN_RESERVED_NAMES:
            raise PermissionError(f"禁止访问 Windows 保留设备名：{seg}")


def is_sensitive_relpath(rel_path: str, denied_globs: list[str]) -> bool:
    """按文件名、路径各分段和标准化相对路径检查是否命中敏感文件规则。"""
    norm = rel_path.replace("\\", "/").strip("/").lower()
    if not norm or norm == ".":
        return False
    raw_parts = [p for p in norm.split("/") if p and p != "."]
    candidates: list[str] = [norm]
    cleaned_parts: list[str] = []
    for part in raw_parts:
        candidates.append(part)
        base_part = part.split(":", 1)[0].rstrip(". ")
        if base_part and base_part != part:
            candidates.append(base_part)
        cleaned_parts.append(base_part or part)
    cleaned_norm = "/".join(cleaned_parts)
    if cleaned_norm != norm:
        candidates.append(cleaned_norm)
    for pattern in denied_globs:
        pat = pattern.lower()
        for cand in candidates:
            if fnmatch.fnmatch(cand, pat):
                return True
    return False


def safe_resolve_in_workspace(
    workspace_root: Path,
    rel_or_abs: str,
    *,
    denied_globs: list[str] | None = None,
    allow_sensitive: bool = False,
) -> tuple[Path, str]:
    """解析目标路径并强制限制在 workspace_root 内部（防 .. 穿越与符号链接逃逸）。"""
    root = workspace_root.resolve()
    raw_in = rel_or_abs or "."
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_in):
        raise PermissionError("非法路径：包含控制字符")
    raw = raw_in.strip() or "."

    # 在调用 .resolve() 之前先拦截 Windows 设备前缀与远程 UNC 路径，防止触发外联 SMB/NTLM 泄露
    if raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./")):
        raise PermissionError(f"拒绝访问设备或扩展前缀路径：{raw}")
    if raw.startswith(("\\\\", "//")):
        root_str = str(root)
        if not root_str.startswith("\\\\") or Path(raw).anchor.lower() != root.anchor.lower():
            raise PermissionError(f"拒绝访问工作区外的 UNC 路径：{raw}")

    candidate = Path(raw)
    if candidate.drive and not candidate.is_absolute():
        raise PermissionError(f"拒绝访问盘符相对路径：{raw}")

    if not candidate.is_absolute():
        _validate_path_segments(raw.replace("\\", "/").split("/"))
    else:
        raw_after_anchor = raw[len(candidate.anchor) :] if candidate.anchor else raw
        raw_parts = [p for p in raw_after_anchor.replace("\\", "/").split("/") if p]
        root_parts_count = max(0, len(root.parts) - (1 if root.anchor else 0))
        _validate_path_segments(raw_parts[root_parts_count:])
        # 无论是否位于 root 内，绝不允许任何非盘符位置出现冒号（NTFS ADS）
        for seg in raw_parts:
            if ":" in seg:
                raise PermissionError(f"非法路径成分（禁止包含冒号/NTFS 数据流）：{seg}")

    target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    if not is_path_within(target, root):
        raise PermissionError(f"路径越界：目标不在工作区 {root} 内")
    rel = target.relative_to(root).as_posix()
    if rel != ".":
        _validate_path_segments(rel.split("/"))
    if not allow_sensitive and denied_globs and rel != "." and is_sensitive_relpath(rel, denied_globs):
        raise PermissionError(f"敏感文件拦截：{rel} 命中 denied_globs 规则，默认禁止读写")
    return target, rel


class AuditLogger:
    """本地 JSONL 审计日志（绝不记录令牌明文或配对码明文）。"""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **fields: Any) -> None:
        record = {
            "ts": round(time.time(), 3),
            "event": event,
            **fields,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)

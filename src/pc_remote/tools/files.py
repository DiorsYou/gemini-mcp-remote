"""工作区内安全文件操作：列举、读取、搜索、Glob、哈希防冲突原子编辑与写入。"""

from __future__ import annotations

import base64
import fnmatch
import io
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import is_path_within
from ..security import atomic_write_bytes, is_sensitive_relpath, safe_resolve_in_workspace, sha256_bytes
from . import AppContext, ToolDef, ToolError, ToolRegistry

DEFAULT_IGNORE_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next"}
_RG_LINE_RE = re.compile(r"^(.*?):(\d+):(.*)$")


def _detect_encoding_and_decode(raw: bytes, requested: str = "auto") -> tuple[str, str]:
    if requested and requested != "auto":
        try:
            return requested, raw.decode(requested)
        except LookupError as exc:
            raise ToolError("E_INVALID_ARGUMENT", f"不支持的字符编码：{requested}") from exc
        except UnicodeDecodeError as exc:
            raise ToolError("E_BINARY_OR_ENCODING", f"无法按 {requested} 解码该文件：{exc}") from exc
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", raw.decode("utf-8-sig")
    try:
        return "utf-8", raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return "gb18030", raw.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise ToolError("E_BINARY_OR_ENCODING", f"无法按 UTF-8 / GB18030 解码该文件：{exc}") from exc


def _encode_text(text: str, encoding: str) -> bytes:
    try:
        return text.encode(encoding)
    except LookupError as exc:
        raise ToolError("E_INVALID_ARGUMENT", f"不支持的字符编码：{encoding}") from exc
    except UnicodeEncodeError as exc:
        raise ToolError("E_INVALID_ARGUMENT", f"无法使用编码 {encoding} 编码文本：{exc}") from exc


def _safe_resolved_rel(full: Path, root: Path) -> str | None:
    """确认路径（含符号链接目标）严格位于工作区内，返回标准化相对路径；越界或损坏链接返回 None。"""
    try:
        resolved = full.resolve()
        if not is_path_within(resolved, root):
            return None
        return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None


def _resolve(args: dict[str, Any], ctx: AppContext, path_key: str = "path") -> tuple[Path, str, Path]:
    ws = ctx.workspaces.resolve_workspace(args.get("workspace"), host=str(args.get("host") or "local"))
    raw_path = str(args.get(path_key) or ".")
    try:
        target, rel = safe_resolve_in_workspace(
            ws.path,
            raw_path,
            denied_globs=ctx.config.denied_globs,
            allow_sensitive=ctx.config.allow_sensitive_reads,
        )
    except PermissionError as exc:
        raise ToolError("E_PERMISSION", str(exc)) from exc
    return target, rel, ws.path


def _snippet_around(text: str, needle: str, radius: int = 200) -> str:
    if not needle:
        return text[: radius * 2]
    idx = text.find(needle[:20])
    if idx < 0:
        return text[: radius * 2]
    start = max(0, idx - radius)
    end = min(len(text), idx + radius)
    return text[start:end]


def _normalize_newlines(content: str, original_has_crlf: bool) -> str:
    if original_has_crlf:
        return content.replace("\r\n", "\n").replace("\n", "\r\n")
    return content


def register_tools(registry: ToolRegistry) -> None:
    def file_list(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        target, rel, root = _resolve(args, ctx)
        if not target.exists():
            raise ToolError("E_NOT_FOUND", f"路径不存在：{rel}")
        if not target.is_dir():
            raise ToolError("E_INVALID_ARGUMENT", f"目标不是目录：{rel}")
        limit = min(int(args.get("limit") or ctx.config.max_file_results), 500)
        entries: list[dict[str, Any]] = []
        truncated = False
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            resolved_rel = _safe_resolved_rel(item, root)
            if resolved_rel is None:
                continue
            item_rel = item.relative_to(root).as_posix()
            if not ctx.config.allow_sensitive_reads and (
                is_sensitive_relpath(item_rel, ctx.config.denied_globs)
                or is_sensitive_relpath(resolved_rel, ctx.config.denied_globs)
            ):
                continue
            try:
                is_dir = item.is_dir()
                size = item.stat().st_size if (not is_dir and item.is_file()) else None
            except OSError:
                continue
            entries.append(
                {
                    "name": item.name,
                    "path": item_rel,
                    "type": "dir" if is_dir else "file",
                    "size": size,
                }
            )
            if len(entries) >= limit:
                truncated = True
                break
        return {"ok": True, "workspace_root": str(root), "path": rel, "entries": entries, "truncated": truncated}

    def file_read(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        target, rel, _ = _resolve(args, ctx)
        if not target.is_file():
            raise ToolError("E_NOT_FOUND", f"文件不存在：{rel}")
        file_size = target.stat().st_size
        if file_size > ctx.config.max_read_bytes * 4:
            raise ToolError("E_TOO_LARGE", f"文件过大（{file_size} 字节），请使用 file_search 或命令行读取片段")
        raw = target.read_bytes()
        enc, text = _detect_encoding_and_decode(raw, str(args.get("encoding") or "auto"))
        lines = text.splitlines()
        total_lines = len(lines)
        start = max(1, int(args.get("start_line") or 1))
        end = int(args.get("end_line") or min(total_lines, start + 399))
        end = max(start, min(total_lines, end)) if total_lines else 0
        slice_lines = lines[start - 1 : end] if total_lines else []
        numbered = "\n".join(f"{start + i}: {line}" for i, line in enumerate(slice_lines))
        truncated = end < total_lines
        if len(numbered) > ctx.config.max_read_bytes:
            numbered = numbered[: ctx.config.max_read_bytes]
            truncated = True
        return {
            "ok": True,
            "path": rel,
            "encoding": enc,
            "newline": "crlf" if b"\r\n" in raw else "lf",
            "sha256": sha256_bytes(raw),
            "size_bytes": len(raw),
            "total_lines": total_lines,
            "start_line": start if total_lines else 0,
            "end_line": end,
            "content": numbered,
            "truncated": truncated,
        }

    def file_edit(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        target, rel, _ = _resolve(args, ctx)
        if not target.is_file():
            raise ToolError("E_NOT_FOUND", f"文件不存在：{rel}")
        expected_hash = str(args.get("expected_hash") or "").strip().lower()
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        if not expected_hash:
            raise ToolError("E_INVALID_ARGUMENT", "必须传入 expected_hash（来自 file_read 返回的 sha256）")
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ToolError("E_INVALID_ARGUMENT", "old_text 必须是非空字符串，new_text 必须是字符串")

        raw = target.read_bytes()
        current_hash = sha256_bytes(raw)
        if current_hash != expected_hash:
            _, cur_text = _detect_encoding_and_decode(raw, str(args.get("encoding") or "auto"))
            raise ToolError(
                "E_CONFLICT",
                "文件自上次读取后已被修改，拒绝覆盖。",
                extra={"current_hash": current_hash, "context_snippet": _snippet_around(cur_text, old_text)},
            )

        enc, text = _detect_encoding_and_decode(raw, str(args.get("encoding") or "auto"))
        has_crlf = "\r\n" in text
        old_norm = _normalize_newlines(old_text, has_crlf) if ("\r\n" not in old_text and has_crlf) else old_text
        new_norm = _normalize_newlines(new_text, has_crlf) if ("\r\n" not in new_text and has_crlf) else new_text

        count = text.count(old_norm)
        if count == 0:
            raise ToolError(
                "E_TARGET_NOT_FOUND",
                "未找到匹配的 old_text。",
                extra={"current_hash": current_hash, "context_snippet": _snippet_around(text, old_text)},
            )
        if count > 1 and not bool(args.get("replace_all", False)):
            raise ToolError(
                "E_AMBIGUOUS_TARGET",
                f"old_text 命中了 {count} 处，请增加上下文或显式传 replace_all=true。",
                extra={"current_hash": current_hash, "match_count": count},
            )

        updated = text.replace(old_norm, new_norm) if args.get("replace_all") else text.replace(old_norm, new_norm, 1)
        out_bytes = _encode_text(updated, enc)
        atomic_write_bytes(target, out_bytes)
        new_hash = sha256_bytes(out_bytes)
        ctx.audit.log("file_edited", path=rel, replacements=count if args.get("replace_all") else 1)
        return {
            "ok": True,
            "path": rel,
            "encoding": enc,
            "replacements": count if args.get("replace_all") else 1,
            "sha256": new_hash,
            "size_bytes": len(out_bytes),
        }

    def file_write(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        target, rel, _ = _resolve(args, ctx)
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolError("E_INVALID_ARGUMENT", "content 必须是字符串")
        encoding = str(args.get("encoding") or "utf-8")
        expect_absent = bool(args.get("expect_absent", False))
        expected_hash = str(args.get("expected_hash") or "").strip().lower()

        if target.exists():
            if not target.is_file():
                raise ToolError("E_INVALID_ARGUMENT", f"目标已存在且不是文件：{rel}")
            if expect_absent:
                raise ToolError("E_CONFLICT", f"文件已存在：{rel}（expect_absent=true）")
            if not expected_hash:
                raise ToolError("E_INVALID_ARGUMENT", "覆写已有文件时必须传入 expected_hash")
            cur_hash = sha256_bytes(target.read_bytes())
            if cur_hash != expected_hash:
                raise ToolError("E_CONFLICT", "文件哈希不匹配，拒绝覆盖。", extra={"current_hash": cur_hash})

        out_bytes = _encode_text(content, encoding)
        atomic_write_bytes(target, out_bytes)
        new_hash = sha256_bytes(out_bytes)
        ctx.audit.log("file_written", path=rel, size=len(out_bytes))
        return {"ok": True, "path": rel, "encoding": encoding, "sha256": new_hash, "size_bytes": len(out_bytes)}

    def file_glob(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        base, base_rel, root = _resolve(args, ctx)
        if not base.is_dir():
            raise ToolError("E_NOT_FOUND", f"目录不存在：{base_rel}")
        pattern = str(args.get("pattern") or "*")
        limit = min(int(args.get("limit") or ctx.config.max_file_results), 500)
        matches: list[str] = []
        truncated = False
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in sorted(dirnames) if d not in DEFAULT_IGNORE_DIRS]
            for fn in sorted(filenames):
                full = Path(dirpath) / fn
                resolved_rel = _safe_resolved_rel(full, root)
                if resolved_rel is None:
                    continue
                rel_ws = full.relative_to(root).as_posix()
                rel_sub = full.relative_to(base).as_posix()
                if not ctx.config.allow_sensitive_reads and (
                    is_sensitive_relpath(rel_ws, ctx.config.denied_globs)
                    or is_sensitive_relpath(resolved_rel, ctx.config.denied_globs)
                ):
                    continue
                if fnmatch.fnmatch(rel_sub, pattern) or fnmatch.fnmatch(fn, pattern):
                    matches.append(rel_ws)
                    if len(matches) >= limit:
                        truncated = True
                        break
            if truncated:
                break
        return {"ok": True, "pattern": pattern, "matches": matches, "truncated": truncated}

    def file_search(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        base, base_rel, root = _resolve(args, ctx)
        if not base.exists():
            raise ToolError("E_NOT_FOUND", f"路径不存在：{base_rel}")
        query = str(args.get("query") or "")
        if not query:
            raise ToolError("E_INVALID_ARGUMENT", "query 不能为空")
        use_regex = bool(args.get("regex", False))
        case_sensitive = bool(args.get("case_sensitive", False))
        file_glob_pat = str(args.get("glob") or "")
        limit = min(int(args.get("limit") or ctx.config.max_search_matches), 400)

        rg = shutil.which("rg")
        if rg and base.is_dir() and not file_glob_pat.startswith("!"):
            cmd = [rg, "--no-heading", "--line-number", "--color", "never", "--max-count", "50"]
            if not use_regex:
                cmd.append("--fixed-strings")
            if not case_sensitive:
                cmd.append("--ignore-case")
            if file_glob_pat:
                cmd.append(f"--glob={file_glob_pat}")
            if not ctx.config.allow_sensitive_reads:
                for pat in ctx.config.denied_globs:
                    cmd.append(f"--glob=!{pat}")
            cmd.extend(["-e", query, "--", "."])
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(base),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    creationflags=0x08000000 if os.name == "nt" else 0,
                )
            except subprocess.TimeoutExpired as exc:
                raise ToolError("E_TIMEOUT", "file_search (ripgrep) 执行超时") from exc
            if proc.returncode == 2:
                err = (proc.stderr or proc.stdout or "").strip()[:300]
                raise ToolError("E_INVALID_ARGUMENT", f"搜索表达式无效：{err}")
            results: list[dict[str, Any]] = []
            truncated = False
            for line in proc.stdout.splitlines():
                m = _RG_LINE_RE.match(line)
                if not m:
                    continue
                fp, ln, txt = m.group(1), m.group(2), m.group(3)
                cand = Path(fp)
                full = cand if cand.is_absolute() else (base / cand)
                resolved_rel = _safe_resolved_rel(full, root)
                if resolved_rel is None:
                    continue
                if not ctx.config.allow_sensitive_reads and is_sensitive_relpath(resolved_rel, ctx.config.denied_globs):
                    continue
                results.append({"path": resolved_rel, "line": int(ln), "text": txt[:300]})
                if len(results) >= limit:
                    truncated = True
                    break
            return {"ok": True, "engine": "ripgrep", "query": query, "matches": results, "truncated": truncated}

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            regex = re.compile(query if use_regex else re.escape(query), flags)
        except re.error as exc:
            raise ToolError("E_INVALID_ARGUMENT", f"无效的正则表达式：{exc}") from exc
        results = []
        truncated = False
        targets = [base] if base.is_file() else []
        if base.is_dir():
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in sorted(dirnames) if d not in DEFAULT_IGNORE_DIRS]
                for fn in sorted(filenames):
                    targets.append(Path(dirpath) / fn)
        for full in targets:
            resolved_rel = _safe_resolved_rel(full, root)
            if resolved_rel is None:
                continue
            rel_ws = full.relative_to(root).as_posix()
            if not ctx.config.allow_sensitive_reads and (
                is_sensitive_relpath(rel_ws, ctx.config.denied_globs)
                or is_sensitive_relpath(resolved_rel, ctx.config.denied_globs)
            ):
                continue
            if file_glob_pat and not (fnmatch.fnmatch(full.name, file_glob_pat) or fnmatch.fnmatch(rel_ws, file_glob_pat)):
                continue
            try:
                if full.stat().st_size > 1_048_576:
                    continue
                raw = full.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                _, text = _detect_encoding_and_decode(raw)
            except Exception:
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    results.append({"path": rel_ws, "line": idx, "text": line[:300]})
                    if len(results) >= limit:
                        truncated = True
                        break
            if truncated:
                break
        return {"ok": True, "engine": "python", "query": query, "matches": results, "truncated": truncated}

    def file_batch_read(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        items = args.get("files")
        if not isinstance(items, list) or not items:
            raise ToolError("E_INVALID_ARGUMENT", "files 必须是非空数组，每项含 path 及可选 start_line/end_line")
        if len(items) > 20:
            raise ToolError("E_INVALID_ARGUMENT", "单次 file_batch_read 最多读取 20 个文件")
        default_ws = args.get("workspace")
        results: list[dict[str, Any]] = []
        total_chars = 0
        max_total_chars = max(1000, min(int(args.get("max_total_chars") or 120_000), 250_000))
        for item in items:
            if isinstance(item, str):
                spec: dict[str, Any] = {"path": item}
            elif isinstance(item, dict):
                spec = dict(item)
            else:
                results.append({"ok": False, "error_code": "E_INVALID_ARGUMENT", "error": "非法条目"})
                continue
            if default_ws and not spec.get("workspace"):
                spec["workspace"] = default_ws
            try:
                if total_chars >= max_total_chars:
                    results.append({"ok": False, "path": spec.get("path"), "error_code": "E_BUDGET_EXCEEDED", "error": "超出批量读取总字符预算"})
                    continue
                res = file_read(spec, ctx)
                content = str(res.get("content") or "")
                remain = max_total_chars - total_chars
                if len(content) > remain:
                    res["content"] = content[:remain]
                    res["truncated"] = True
                total_chars += len(str(res.get("content") or ""))
                results.append(res)
            except ToolError as exc:
                err = exc.to_payload()
                err["path"] = spec.get("path")
                results.append(err)
        return {"ok": True, "count": len(results), "total_chars": total_chars, "results": results}

    def file_batch_edit(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        edits = args.get("edits")
        if not isinstance(edits, list) or not edits:
            raise ToolError("E_INVALID_ARGUMENT", "edits 必须是非空数组")
        if len(edits) > 20:
            raise ToolError("E_INVALID_ARGUMENT", "单次 file_batch_edit 最多提交 20 项修改")
        default_ws = args.get("workspace")
        results: list[dict[str, Any]] = []
        succeeded = 0
        for item in edits:
            if not isinstance(item, dict):
                results.append({"ok": False, "error_code": "E_INVALID_ARGUMENT", "error": "非法修改条目"})
                continue
            spec = dict(item)
            if default_ws and not spec.get("workspace"):
                spec["workspace"] = default_ws
            try:
                res = file_edit(spec, ctx)
                results.append(res)
                succeeded += 1
            except ToolError as exc:
                err = exc.to_payload()
                err["path"] = spec.get("path")
                results.append(err)
        return {"ok": succeeded == len(results), "succeeded": succeeded, "total": len(results), "results": results}

    def file_read_image(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        target, rel, _ = _resolve(args, ctx)
        if not target.is_file():
            raise ToolError("E_NOT_FOUND", f"图片不存在：{rel}")
        if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
            raise ToolError("E_INVALID_ARGUMENT", f"不支持的图片格式：{target.suffix}")
        raw_size = target.stat().st_size
        if raw_size > 20 * 1024 * 1024:
            raise ToolError("E_TOO_LARGE", f"图片过大（{raw_size} 字节）")
        from PIL import Image, UnidentifiedImageError

        fmt = "PNG" if str(args.get("format") or "jpeg").lower() == "png" else "JPEG"
        mime = "image/png" if fmt == "PNG" else "image/jpeg"
        try:
            with Image.open(target) as im:
                orig_w, orig_h = im.size
                has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                if fmt == "JPEG":
                    if has_alpha:
                        rgba = im.convert("RGBA")
                        bg = Image.new("RGB", rgba.size, (255, 255, 255))
                        bg.paste(rgba, mask=rgba.getchannel("A"))
                        img = bg
                    else:
                        img = im.convert("RGB")
                else:
                    img = im.convert("RGBA") if has_alpha else im.convert("RGB")
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ToolError("E_INVALID_ARGUMENT", f"无法解析图片文件：{exc}") from exc
        max_w = max(256, min(int(args.get("max_width") or 1024), 1920))
        if img.width > max_w:
            img = img.resize((max_w, max(1, int(img.height * (max_w / img.width)))), Image.Resampling.LANCZOS)
        quality = max(30, min(int(args.get("quality") or 80), 95))
        bio = io.BytesIO()
        if fmt == "JPEG":
            img.save(bio, format="JPEG", quality=quality, optimize=True)
        else:
            img.save(bio, format="PNG", optimize=True)
        encoded = base64.b64encode(bio.getvalue()).decode("ascii")
        payload: dict[str, Any] = {
            "ok": True,
            "path": rel,
            "format": fmt.lower(),
            "mime_type": mime,
            "orig_width": orig_w,
            "orig_height": orig_h,
            "width": img.width,
            "height": img.height,
            "size_bytes": len(bio.getvalue()),
        }
        if bool(args.get("include_image_base64", True)):
            payload["image_base64"] = encoded
        if bool(args.get("include_image_content", False)):
            payload["_image_content"] = {"data": encoded, "mimeType": mime}
        return payload

    registry.register(
        ToolDef(
            name="file_list",
            description="列出工作区内指定目录的文件和子目录（自动跳过命中 denied_globs 的敏感文件）。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string", "description": "相对工作区路径，默认 ."},
                    "limit": {"type": "integer"},
                },
            },
            min_access="read",
            handler=file_list,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_read",
            description="读取工作区内文本文件（带行号、编码、换行风格和 sha256 防冲突校验码）。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "encoding": {"type": "string", "description": "默认 auto"},
                },
                "required": ["path"],
            },
            min_access="read",
            handler=file_read,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_glob",
            description="按 glob 通配符在工作区内查找文件路径（自动跳过 .git/node_modules/.venv 等目录）。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "pattern": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
            min_access="read",
            handler=file_glob,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_search",
            description="在工作区内按字面量或正则搜索文本（优先使用 ripgrep，未安装时自动回退 Python）。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "query": {"type": "string"},
                    "regex": {"type": "boolean"},
                    "case_sensitive": {"type": "boolean"},
                    "glob": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
            min_access="read",
            handler=file_search,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_edit",
            description="按 expected_hash（sha256）原子编辑工作区文本文件，保留原编码和换行符，防止覆盖并发修改。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "expected_hash": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                    "encoding": {"type": "string"},
                },
                "required": ["path", "expected_hash", "old_text", "new_text"],
            },
            min_access="write",
            handler=file_edit,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_write",
            description="原子创建新文件（expect_absent=true）或带哈希校验覆写已有文件。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "expect_absent": {"type": "boolean"},
                    "expected_hash": {"type": "string"},
                    "encoding": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            min_access="write",
            handler=file_write,
            category="files",
        )
    )
    registry.register(
        ToolDef(
            name="file_batch_read",
            description="一次批量读取多个文本文件（最多 20 个），减少网页端回合数和确认弹窗。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "files": {
                        "type": "array",
                        "description": "字符串路径或 {path, start_line?, end_line?, encoding?, workspace?} 对象列表。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "workspace": {"type": "string"},
                                "start_line": {"type": "integer"},
                                "end_line": {"type": "integer"},
                                "encoding": {"type": "string"},
                            },
                            "required": ["path"],
                        },
                    },
                    "max_total_chars": {"type": "integer"},
                },
                "required": ["files"],
            },
            min_access="read",
            handler=file_batch_read,
            category="files",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="file_batch_edit",
            description="一次批量执行多项带 expected_hash（sha256）校验的原子编辑（最多 20 项），减少确认弹窗。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "edits": {
                        "type": "array",
                        "description": "每项含 path, expected_hash, old_text, new_text（可选 replace_all, workspace）。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "expected_hash": {"type": "string"},
                                "old_text": {"type": "string"},
                                "new_text": {"type": "string"},
                                "replace_all": {"type": "boolean"},
                                "workspace": {"type": "string"},
                                "encoding": {"type": "string"},
                            },
                            "required": ["path", "expected_hash", "old_text", "new_text"],
                        },
                    },
                },
                "required": ["edits"],
            },
            min_access="write",
            handler=file_batch_edit,
            category="files",
            annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="file_read_image",
            description="读取工作区内的本地图片（png/jpg/webp/bmp/gif），默认返回压缩后的 Base64 JPEG 供 Gemini 视觉查看。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "format": {"type": "string", "enum": ["jpeg", "png"]},
                    "max_width": {"type": "integer"},
                    "quality": {"type": "integer"},
                    "include_image_base64": {"type": "boolean"},
                    "include_image_content": {"type": "boolean"},
                },
                "required": ["path"],
            },
            min_access="read",
            handler=file_read_image,
            category="files",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )

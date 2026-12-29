"""只读 Git 工具：git_status / git_diff / git_log（标为 readOnlyHint=true，看改动免走高危 job_run）。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..security import safe_resolve_in_workspace
from . import AppContext, ToolDef, ToolError, ToolRegistry


def _run_git(cwd: Path, git_args: list[str], *, timeout: int = 15, max_chars: int = 40_000) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise ToolError("E_GIT_MISSING", "本机未找到 git 命令")
    cmd = [git_bin, "-c", "core.quotepath=false", "--no-pager", *git_args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError("E_TIMEOUT", "git 命令执行超时") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:500]
        raise ToolError("E_GIT_ERROR", f"git 执行失败（code={proc.returncode}）：{err}")
    out = proc.stdout or ""
    if len(out) > max_chars:
        return out[:max_chars] + f"\n... [output truncated at {max_chars} chars]"
    return out


def _resolve_repo_root(args: dict[str, Any], ctx: AppContext) -> Path:
    ws = ctx.workspaces.resolve_workspace(args.get("workspace"), host=str(args.get("host") or "local"))
    if not ws.path.is_dir():
        raise ToolError("E_NOT_FOUND", f"工作区目录不存在：{ws.path}")
    return ws.path


def _build_git_exclude_pathspecs(denied_globs: list[str]) -> list[str]:
    specs: list[str] = []
    seen: set[str] = set()
    for raw_pat in denied_globs:
        pat = raw_pat.replace("\\", "/").strip().lstrip("/")
        if not pat:
            continue
        candidates = [pat, f"**/{pat}"] if not pat.startswith("**/") else [pat]
        if not pat.endswith("/**") and not pat.endswith("*"):
            candidates.extend([f"{pat}/**", f"**/{pat}/**"])
        for cand in candidates:
            spec = f":(exclude,glob,icase){cand}"
            if spec not in seen:
                seen.add(spec)
                specs.append(spec)
    return specs


def register_tools(registry: ToolRegistry) -> None:
    def git_status(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        root = _resolve_repo_root(args, ctx)
        branch = _run_git(root, ["branch", "--show-current"], max_chars=200).strip()
        if not branch:
            try:
                branch = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], max_chars=200).strip()
            except ToolError:
                branch = ""
        short_out = _run_git(root, ["status", "--short", "--branch"], max_chars=20_000)
        return {"ok": True, "workspace_root": str(root), "branch": branch, "status": short_out}

    def git_diff(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        root = _resolve_repo_root(args, ctx)
        git_args = ["diff", "--stat"] if bool(args.get("stat_only", False)) else ["diff"]
        if bool(args.get("staged", False)):
            git_args.append("--cached")
        rel_path = str(args.get("path") or "").strip()
        excludes = [] if ctx.config.allow_sensitive_reads else _build_git_exclude_pathspecs(ctx.config.denied_globs)
        if rel_path:
            try:
                _, safe_rel = safe_resolve_in_workspace(
                    root,
                    rel_path,
                    denied_globs=ctx.config.denied_globs,
                    allow_sensitive=ctx.config.allow_sensitive_reads,
                )
            except PermissionError as exc:
                raise ToolError("E_PERMISSION", str(exc)) from exc
            git_args.extend(["--", safe_rel, *excludes])
        elif excludes:
            git_args.extend(["--", ".", *excludes])
        max_chars = max(1000, min(int(args.get("max_chars") or 30_000), 100_000))
        diff_out = _run_git(root, git_args, max_chars=max_chars)
        return {"ok": True, "staged": bool(args.get("staged", False)), "diff": diff_out}

    def git_log(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        root = _resolve_repo_root(args, ctx)
        count = max(1, min(int(args.get("limit") or 10), 50))
        fmt = "%h | %ad | %an | %s"
        out = _run_git(root, ["log", f"-n{count}", "--date=short", f"--pretty=format:{fmt}"], max_chars=20_000)
        return {"ok": True, "commits": [line for line in out.splitlines() if line.strip()]}

    ro_hints = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

    registry.register(
        ToolDef(
            name="git_status",
            description="只读查看工作区 Git 分支与变更状态（比走 job_run 更快且免高危命令提示）。",
            input_schema={"type": "object", "properties": {"workspace": {"type": "string"}}},
            min_access="read",
            handler=git_status,
            category="git",
            annotations=ro_hints,
        )
    )
    registry.register(
        ToolDef(
            name="git_diff",
            description="只读查看工作区 Git diff（支持 staged、stat_only、限定单文件 path，自动拦敏感文件）。",
            input_schema={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "path": {"type": "string"},
                    "staged": {"type": "boolean"},
                    "stat_only": {"type": "boolean"},
                    "max_chars": {"type": "integer"},
                },
            },
            min_access="read",
            handler=git_diff,
            category="git",
            annotations=ro_hints,
        )
    )
    registry.register(
        ToolDef(
            name="git_log",
            description="只读查看工作区最近 N 条 Git 提交摘要（默认 10 条，最多 50 条）。",
            input_schema={
                "type": "object",
                "properties": {"workspace": {"type": "string"}, "limit": {"type": "integer"}},
            },
            min_access="read",
            handler=git_log,
            category="git",
            annotations=ro_hints,
        )
    )

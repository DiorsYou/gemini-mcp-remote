---
name: pc-remote-mcp-control
description: Guide for using the connected pc-remote-mcp tools when the user asks to inspect or edit local files, check Git status, run tests, check system stats, view local images, or work with approved browser tabs and desktop windows.
---

# PC Remote MCP Workflow

Use the connected `pc-remote-mcp` integration when the user asks for help with their local computer, projects, files, or desktop windows.

## 1. Session Start & Workspaces
- At the beginning of a new task on the local computer, call `session_bootstrap` once to check the active runtime, permissions, available tools, and registered workspaces.
- Call `workspace_list` before accessing files so you pass the exact workspace name (for example, the default sample workspace is `demo`).
- When the user mentions a project folder without an exact path, inspect registered workspaces first instead of guessing drive letters or absolute paths.
- For simple connectivity tests or temporary demo files, use the `demo` workspace.

## 2. Files, Git & Tasks
- When the user asks about the code they are viewing, selecting, or debugging in VS Code, call `vscode_get_context` first (pass `include_surrounding_lines` when nearby context helps) to inspect their active file, cursor line, selection, and diagnostics.
- Prefer `file_batch_read` when reading multiple files and `file_batch_edit` when applying multiple edits.
- Always read a file first to obtain its `sha256` hash and pass it as `expected_hash` when editing. If `E_CONFLICT` occurs, re-read the file before retrying.
- Prefer read-only `git_status`, `git_diff`, and `git_log` to inspect repository changes instead of running shell commands.
- Use `file_search` and `file_glob` to locate code inside a workspace.
- Use `file_read_image` to inspect local image files (PNG, JPEG, WebP, BMP, GIF).
- Use `system_stats` for CPU count, memory usage, disk space, and uptime.
- Use `job_run` for builds, tests, or long-running scripts, then track progress with `job_logs` using `stdout_cursor` and `stderr_cursor`.
- Use `notify_user` to show a local Windows notification when a long task finishes or needs user attention.

## 3. Browser Tabs & Desktop Windows
- Use `browser_bg` (`status`, `open`, `read`, `fill`, `click`, `close`) only on HTTPS websites the user has explicitly authorized in the browser extension popup. Stop immediately if the user takes over the tab.
- For desktop inspection, call `desktop_lease` with `begin_use` first, locate windows with `desktop_observe`, and call `desktop_lease` with `end_use` when finished.
- If the client does not display standard MCP image blocks, request `include_image_base64: true`, `format: "jpeg"`, and `max_width: 1024`.
- Only interact with inactive background windows and respect `human_yielded` or `E_FOREGROUND_PROTECTED`.

## 4. Confirmation
- Ask the user for explicit confirmation before deleting files in bulk, changing network or system settings, registering sensitive directories, or sending external messages.

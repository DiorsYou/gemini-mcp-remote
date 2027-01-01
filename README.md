# pc-remote-mcp

English | [简体中文](README.zh-CN.md) | [llms.txt](llms.txt)

A Windows remote MCP (Model Context Protocol) gateway built with Python (`uv`) and a Manifest V3 Chromium extension. Connect it to Google Gemini **Custom apps** over HTTPS to let Gemini inspect and edit local code, run detached background jobs, interact with explicitly authorized Edge/Chrome background tabs, and observe or operate non-foreground Windows UIA windows.

> **Status**: This is an early-stage experimental personal project, actively used and iterated on by the author without long-term or large-scale validation. Since it can access local files, commands, and desktop windows, please review the [Disclaimer](#disclaimer) below and start with `access_level = "read"`.

---

## Key Features

- **27 Built-in MCP Tools Across 4 Access Levels** — Graduated permissions (`read` / `write` / `project` / `full`) covering workspace management, atomic hash-checked single & batch file operations, image reading, read-only Git inspection, live VS Code editor context (`vscode_get_context`), detached background jobs, background browser tabs, and Windows UIA desktop automation.
- **OAuth 2.1 Designed for Long Sessions** — Full RFC 9728 / RFC 8414 / RFC 7591 (DCR) + PKCE S256 + 10-minute one-time pairing codes. Uses a 2-hour access token TTL and a 5-minute refresh-token rotation grace period to survive tunnel blips, concurrent multi-node refreshes, and brief gateway restarts without disconnecting, while keeping `pc-remote revoke` immediate across processes.
- **Local-Only Control Panel (`/ui`)** — Loopback-only dashboard at `http://127.0.0.1:18731/ui` with a one-click Kill Switch (pause/resume all remote calls), session-scoped permission switching (in-memory, resets on restart; switching to `full` starts the browser bridge dynamically), pairing code generation, token revocation, and real-time audit logs.
- **Silent Background Execution** — Runs headlessly under `pythonw.exe` via Windows Task Scheduler (user-level, no admin required), with `CREATE_NO_WINDOW` applied across tool subprocesses (`git`, `rg`, PowerShell/cmd jobs, `taskkill`, `cloudflared`, and desktop notifications) to avoid console popups.
- **Global CLI & Bilingual Desktop Switch** — Install a user-level `pc-remote` command (without exposing `.venv\Scripts` on `PATH`) that auto-discovers `config.toml` from any directory, plus a resizable, bilingual (`EN / 中文`) async WinForms desktop switch (`scripts/mcp-switch.ps1`) that launches pure user-mode background processes (avoiding AV/Task Scheduler blocks), opens a multi-account Gemini standalone side window, and auto-tiles VS Code / browser / Gemini with customizable column order and optional linked auto-fill.
- **VS Code Companion Extension (`vscode-extension/`)** — Zero-dependency local extension (`scripts/install-vscode.ps1`) that syncs your active file, cursor line, selected code, open tabs, and diagnostics to `state\vscode_context.json` (zero network/API calls, workspace-sandboxed and sensitive-file filtered) so you can highlight code in VS Code and ask Gemini side-by-side.
- **Resilient Cloudflare Tunnel Runner** — Auto-inherits Windows system proxy settings (excluding `127.0.0.1,localhost,::1`), passes the token via `--token-file` (keeping it out of process command lines), forces HTTP/2 + IPv4 edge connections (`--protocol http2 --edge-ip-version 4`), runs an in-process backoff supervisor with Windows Job Object cleanup, and writes timestamped, auto-rotating logs.
- **Extensible Architecture** — Drop Python plugins into `plugins/`, add custom desktop backends (e.g., Windows Child Session), or route across multiple hosts via the workspace `host` field.

---

## Architecture

```text
Gemini Web (gemini.google.com, Custom apps)
        │  Public HTTPS (OAuth 2.1 DCR + PKCE S256 + 10-min one-time pairing code)
        ▼
HTTPS Tunnel (Cloudflare Named Tunnel / Tailscale Funnel / Quick Tunnel)
        │  Forwards to loopback http://127.0.0.1:18731
        ▼
pc-remote-mcp Gateway (127.0.0.1:18731, headless pythonw.exe)
        ├── Workspaces, Files (single/batch/image), Read-Only Git, Detached Jobs
        ├── Local-Only Dashboard (/ui: Kill Switch, access level, pairing, audit log)
        ├── Edge / Chrome Background Tab Bridge (MV3 extension + Native Messaging)
        └── Windows Non-Foreground UIA Automation + Screenshots + Toast Notifications
```

---

## Quick Start

### Prerequisites

- Windows 10 / 11
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)
- If PowerShell blocks local `.ps1` scripts on a fresh Windows install, run once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` (or launch scripts with `-ExecutionPolicy Bypass`).

### 1. Clone, Install, and Initialize

```powershell
git clone https://github.com/DiorsYou/gemini-mcp-remote.git
cd gemini-mcp-remote

uv sync --extra dev
.\.venv\Scripts\pc-remote.exe init --dir .
.\scripts\install-cli.ps1
```

This creates `config.toml` (defaulting to `access_level = "read"`), `state\`, `plugins\`, a safe `demo-workspace\`, and registers a user-level `pc-remote` shim at `bin\pc-remote.cmd` (adding only `bin\` to your user `PATH`).

After opening a new terminal, `pc-remote` works from any directory and resolves `config.toml` in the following priority order:
1. Explicit `--config` / `-c`
2. Environment variable `PC_REMOTE_CONFIG`
3. `config.toml` in the current working directory
4. `config.toml` in the repository root

To uninstall the global CLI shim: `.\scripts\install-cli.ps1 -Uninstall`.

To authorize your own project folder (beyond the default `demo-workspace`), append a `[[workspaces]]` block in `config.toml` and restart the gateway:

```toml
[[workspaces]]
name = "my-project"
path = "C:/path/to/my-project"
host = "local"
```

> **Tip:** `pc-remote init` starts with `access_level = "read"` in `config.toml` so you can verify connectivity safely, then raise it to `"write"`, `"project"`, or `"full"` as needed.

### 2. Expose Over Public HTTPS (Pick One)

Gemini Custom apps require a publicly reachable HTTPS endpoint.

#### Option A: Cloudflare Named Tunnel (Fixed Custom Domain)
1. Download official `cloudflared-windows-amd64.exe` from [Cloudflare Releases](https://github.com/cloudflare/cloudflared/releases) and save it to `bin\cloudflared.exe` (installing `cloudflared` on `PATH`, e.g. via `winget install Cloudflare.cloudflared`, also works).
2. In Cloudflare Zero Trust (**Networks → Tunnels**), create a tunnel and map a public hostname (e.g., `mcp.example.com`) to `http://127.0.0.1:18731` (leave Path empty and Access disabled).
3. Run the script below once, paste the Dashboard Tunnel Token when prompted (input is hidden and saved locally to `state\cf-tunnel-token.txt`, excluded by `.gitignore`), verify connectivity, then press `Ctrl+C` to stop the foreground test before starting background mode in Step 3:
   ```powershell
   .\scripts\start-tunnel-token.ps1
   ```
   Or, if you use a locally-managed `tunnel.yml` config file (note: `install-tasks.ps1` and `mcp-switch.ps1` manage token-mode tunnels only):
   ```yaml
   tunnel: <tunnel-id>
   credentials-file: C:\Users\<you>\.cloudflared\<tunnel-id>.json
   ingress:
     - hostname: mcp.example.com
       service: http://127.0.0.1:18731
     - service: http_status:404
   ```
   ```powershell
   .\scripts\start-tunnel-cloudflare.ps1 -Config .\tunnel.yml
   ```
4. Set `public_url = "https://mcp.example.com"` in `config.toml` (no path, no trailing slash).

For detailed Cloudflare Tunnel setup and Windows troubleshooting (such as root certificates and system proxy settings), see [docs/SETUP_AND_MIGRATION.md](docs/SETUP_AND_MIGRATION.md) (Chinese).

#### Option B: Tailscale Funnel (Free Fixed Domain, No Custom Domain Needed)
1. Install Tailscale (`winget install Tailscale.Tailscale`), sign in, and enable **MagicDNS** + **HTTPS / Funnel** in the Tailscale admin console.
2. Start the funnel (runs persistently in the background via the Tailscale service):
   ```powershell
   .\scripts\start-tunnel-tailscale.ps1 -Port 18731
   ```
3. Copy the output `https://<host>.<tailnet>.ts.net` into `config.toml` as `public_url`.

#### Option C: Cloudflare Quick Tunnel (Temporary Testing Only)
> Requires `cloudflared` (`bin\cloudflared.exe` or on `PATH`). Generates a random URL on each restart, which invalidates OAuth bindings.

Run the all-in-one demo script (starts Quick Tunnel with system proxy inheritance + HTTP/2, generates a pairing code, and starts the gateway):

```powershell
.\scripts\quick-demo.ps1
```

Or run the standalone Quick Tunnel script and copy the printed `https://<random>.trycloudflare.com` URL into `config.toml` as `public_url`:

```powershell
.\scripts\start-tunnel-quick.ps1 -Port 18731
```

### 3. Start the Gateway and Tunnel

Choose whichever mode fits your workflow:

- **Desktop GUI switch (on-demand start/stop, no Task Scheduler required):**
  ```powershell
  .\scripts\mcp-switch.ps1 -CreateShortcut
  # Optional custom desktop icon name / also create a standalone one-click side-by-side workspace shortcut:
  .\scripts\mcp-switch.ps1 -CreateShortcut -CreateWorkspaceShortcut
  ```
  Places a zero-flash shortcut on your Desktop. Double-click it to open a resizable, single-instance WinForms panel (auto-detects system UI language with an instant **EN / 中文** toggle and `-Lang zh|en` flag) that starts/stops the gateway and Cloudflare Tunnel as pure user-mode background processes (remains running after closing the window), opens a standalone Chrome/Edge Gemini side window (with `/u/0`–`/u/9` multi-account selector), auto-tiles VS Code / browser / Gemini side-by-side (`Tile Desk` / `并排工作台`, with 4 presets including Browser + Gemini, freely customizable column order & one-click left/right swap, customizable ratios, and an optional **Linked Auto-Fill** toggle that resizes the neighbor while dragging a shared border and auto-exits when any tiled window closes), launches `/ui`, generates pairing codes, and runs self-tests.
- **Background auto-start via Task Scheduler (headless, user-level):**
  ```powershell
  .\scripts\install-tasks.ps1
  # Remove scheduled tasks:
  .\scripts\install-tasks.ps1 -Unregister
  ```
  Registers `PC Remote MCP Gateway` (and `PC Remote MCP Tunnel` when `state\cf-tunnel-token.txt` and `bin\cloudflared.exe` or `cloudflared` on `PATH` exist), writing timestamped logs to `state\gateway.log` and `state\tunnel.log`.
- **Foreground terminal mode (debugging):**
  ```powershell
  .\scripts\start-gateway.ps1
  ```

### 4. Connect to Gemini Web

1. Open [https://gemini.google.com/apps](https://gemini.google.com/apps) → **Custom apps → Add a custom app**.
2. Enter:
   - **Name**: `PC Remote MCP`
   - **URL**: `https://<your-domain>/mcp`
   - Leave Client ID and Client Secret blank (OAuth 2.1 DCR is handled automatically).
3. When redirected to `/authorize`, generate a 10-minute one-time pairing code from any terminal (or click the button in `http://127.0.0.1:18731/ui`):
   ```powershell
   pc-remote pair
   ```
4. Enter the pairing code in the browser authorization form to complete binding.
5. *(Optional)* Upload the `skills\pc-remote-mcp-control` folder as a Gemini Skill (or use `skills\gemini-pc-remote-control.md` as custom instructions).
6. To revoke all active OAuth tokens and pairing codes immediately:
   ```powershell
   pc-remote revoke
   ```

---

## Optional: VS Code Live Context Companion (`read` Access)

Syncs the active VS Code file, cursor position, selected code, and diagnostics to the local gateway for side-by-side coding and code walkthroughs with Gemini Web (uses your Gemini web subscription without a separate API key).

1. Install the zero-dependency local VS Code companion extension (no Node/npm/vsce required):
   ```powershell
   .\scripts\install-vscode.ps1
   # Uninstall:
   .\scripts\install-vscode.ps1 -Uninstall
   ```
2. Reload VS Code (`Ctrl+Shift+P` → `Developer: Reload Window`). A subtle `MCP Sync` status bar item appears in the bottom-right corner (click to pause/resume anytime).
3. Click **Gemini 侧窗** (Gemini Side Window) in the desktop switch (or run `Start-Process chrome --app=https://gemini.google.com/app` in PowerShell) and dock it next to VS Code.
4. **Just ask, or right-click to quote**: Highlight any code in VS Code and ask Gemini directly (context syncs automatically every 250ms), or right-click in the editor (**`MCP: 引用选中代码到 Gemini`** / Quote selected code to Gemini) or in the Explorer file tree (**`MCP: 引用此文件/目录到 Gemini`** / Quote file/folder to Gemini) to copy a `@file:L1-L2` reference into the clipboard (`Ctrl+Alt+G` also works) and paste it into Gemini.
   - Purely local JSON sync (`state\vscode_context.json`), zero network or Cookie access;
   - The extension filters built-in sensitive filename patterns locally, while the gateway enforces your configured `denied_globs` and authorized `[[workspaces]]` boundaries before exposing any path, selection, tab, or diagnostic to MCP clients (add your project directory under `[[workspaces]]` in `config.toml` and restart the gateway — see Step 1).

---

## Optional: Edge / Chrome Background Extension (`full` Access)

1. Open `edge://extensions` or `chrome://extensions`, enable **Developer mode**, and click **Load unpacked** → select `chrome-extension\`.
2. Copy the 32-character lowercase extension ID and register the Native Messaging host (user-level HKCU, no admin required):
   ```powershell
   .\scripts\register-chrome.ps1 -ExtensionId <32-char-id> -Browser Both
   ```
   `-Browser` accepts `Both` (default), `Edge`, or `Chrome`. Pass `-StateDir <path>` only if you configured a custom `state_dir` (defaults to `<repo>\state`), and pass `-Unregister` to remove.
3. Ensure the gateway is running with `full` access (set `access_level = "full"` in `config.toml` and restart, or switch to `full` in `http://127.0.0.1:18731/ui`, which starts the local browser bridge dynamically for the current session and resets on restart unless saved in `config.toml`).
4. Visit an HTTPS site you want AI assistance on, click the extension icon, and choose **允许当前网站并连接** (Allow current site and connect).
   - Zero `cookies`, `history`, or `debugger` permissions;
   - Operates only in muted background tabs and skips password, OTP/verification-code, and payment inputs;
   - Switching to the tab manually immediately hands control back to you.

---

## Tools & Access Levels

Access levels are cumulative: `read` < `write` < `project` < `full`.

| Level | Category | Tools |
| :--- | :--- | :--- |
| `read` | System & Workspace | `session_bootstrap`, `pc_doctor`, `system_stats`, `workspace_list` |
| `read` | Files | `file_list`, `file_read`, `file_glob`, `file_search`, `file_batch_read`, `file_read_image` |
| `read` | Git (Read-Only) | `git_status`, `git_diff`, `git_log` |
| `read` | Editor Context | `vscode_get_context` |
| `write` | System | `notify_user` |
| `write` | Files | `file_edit`, `file_write`, `file_batch_edit` |
| `project` | Background Jobs | `job_run`, `job_list`, `job_logs`, `job_cancel` |
| `full` | Workspace, Browser & Desktop | `workspace_register`, `browser_bg`, `desktop_lease`, `desktop_observe`, `desktop_act` |

All tools expose accurate MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) so read-only calls do not trigger unnecessary confirmation prompts.

---

## CLI & Scripts Reference

### `pc-remote` CLI

| Command | Description |
| :--- | :--- |
| `pc-remote init --dir <path>` | Create `config.toml`, `state\`, `plugins\`, and `demo-workspace\` |
| `pc-remote serve` | Run the local Streamable HTTP MCP + OAuth gateway |
| `pc-remote pair [--ttl 600]` | Generate a one-time OAuth pairing code (default 10 min, 5-attempt limit) |
| `pc-remote revoke` | Immediately revoke all issued tokens, auth codes, and pairing codes |
| `pc-remote doctor` | Print environment, workspace, UIA, bridge, and tool diagnostics as JSON |

### PowerShell Scripts (`scripts\`)

| Script | Purpose |
| :--- | :--- |
| `install-cli.ps1` | Register / uninstall (`-Uninstall`) global `pc-remote` CLI shim |
| `install-vscode.ps1` | Install / uninstall (`-Uninstall`) local VS Code context-sync companion extension |
| `install-tasks.ps1` | Register / remove (`-Unregister`) headless logon & keepalive scheduled tasks |
| `mcp-switch.ps1` | Bilingual (`EN / 中文`) resizable async WinForms desktop switch (`-CreateShortcut`, `-CreateWorkspaceShortcut`, `-Lang zh\|en`; pure user-mode start/stop, multi-account Gemini side window, and customizable side-by-side workspace tiler) |
| `start-gateway.ps1` | Run the gateway in the foreground |
| `start-tunnel-token.ps1` | Start a Cloudflare Named Tunnel via Dashboard token (`-ResetToken` to replace) |
| `start-tunnel-cloudflare.ps1` | Start a Cloudflare Tunnel using `tunnel.yml` |
| `start-tunnel-tailscale.ps1` | Start a Tailscale Funnel |
| `start-tunnel-quick.ps1` | Start a temporary Cloudflare Quick Tunnel |
| `quick-demo.ps1` | One-command Quick Tunnel + pairing code + gateway demo |
| `register-chrome.ps1` | Register / unregister (`-Unregister`) Edge/Chrome Native Messaging host |
| `selftest.ps1` | End-to-end check: `doctor`, `/healthz`, public OAuth metadata, bridge & tasks |

---

## Project Layout & Extensibility

```text
.
├── config.example.toml              # Configuration template (copied to config.toml)
├── src/pc_remote/
│   ├── config.py                    # Access levels (read/write/project/full) & validation
│   ├── security.py                  # Path sandbox, sensitive-file filter, SHA-256, audit log
│   ├── auth.py                      # OAuth 2.1 (DCR, PKCE S256, 2h TTL, 5m refresh grace)
│   ├── mcp_server.py                # Streamable HTTP MCP gateway & plugin loader
│   ├── local_ui.py                  # Loopback-only /ui control panel & Kill Switch
│   ├── native_host.py               # Python Chrome/Edge Native Messaging bridge
│   ├── _gateway_runner.py           # Headless gateway runner with log rotation
│   ├── _tunnel_runner.py            # Headless IPv4 Cloudflare Tunnel supervisor
│   ├── _job_runner.py               # Detached background command executor
│   ├── _desktop_tile.py             # DPI/DWM-aware side-by-side workspace tiler & linked auto-fill watcher
│   ├── cli.py                       # CLI entry point & config.toml auto-discovery
│   └── tools/
│       ├── workspace.py             # Workspace registry (multi-host ready)
│       ├── files.py                 # Single/batch read & edit, search, glob, image read
│       ├── git_tools.py             # Read-only git status / diff / log
│       ├── editor_context.py        # Workspace-sandboxed VS Code live context reader
│       ├── jobs.py                  # Detached jobs (run / list / logs / cancel)
│       ├── browser_bridge.py        # Authenticated loopback TCP bridge for MV3 extension
│       ├── desktop_win.py           # Non-foreground Windows UIA & screenshots
│       └── system.py                # session_bootstrap, pc_doctor, system_stats, notify_user
├── chrome-extension/                # Manifest V3 extension for Edge / Chrome
├── vscode-extension/                # Zero-dependency VS Code context-sync companion extension
├── plugins/                         # Drop-in custom tool plugins (see _example_plugin.py)
├── scripts/                         # Setup, tunnels, CLI installer, tasks, GUI switch, selftest
├── skills/                          # Gemini Skill package (pc-remote-mcp-control/SKILL.md)
├── docs/                            # Cloudflare & migration guide
└── tests/                           # Unit and end-to-end OAuth/MCP tests
```

### Extending the Gateway

- **Custom tools**: Drop a `*.py` file into `plugins/` implementing `register_tools(registry, ctx)` and restart the gateway.
- **Windows Child Session desktop backend**: Subclass `DesktopBackend` and register it under `ctx.desktop.backends["child"]`.
- **Multi-host routing**: Extend the `host` field already present in `[[workspaces]]`.

---

## Testing & Verification

```powershell
# Run the full test suite
.\.venv\Scripts\pytest.exe -v

# Run end-to-end local and public diagnostics
.\scripts\selftest.ps1 -PublicUrl https://<your-domain>
```

---

## Security Model

- **Loopback-only binding**: The gateway refuses to bind to non-loopback addresses (`listen_host` must be `127.0.0.1`, `localhost`, or `::1`) and validates HTTP `Host` headers against an allowlist to prevent DNS rebinding.
- **Hashed OAuth state on disk**: OAuth access tokens, refresh tokens, authorization codes, and pairing codes are stored only as SHA-256 digests in `state\oauth_state.json`. Pairing codes are single-use, expire in 10 minutes, and self-invalidate after 5 wrong guesses. The Cloudflare Tunnel token (`state\cf-tunnel-token.txt`, passed to `cloudflared` via `--token-file` rather than CLI arguments) and ephemeral browser bridge token (`state\browser_bridge.json`) remain local inside gitignored `state\`.
- **Local-only `/ui` isolation**: `/ui` and `/api/local/*` reject any request carrying reverse-proxy headers (`cf-connecting-ip`, `x-forwarded-for`, etc.) and require a custom `X-PC-Remote-UI: 1` header plus loopback `Origin` for mutations.
- **Workspace & file guardrails**: Neither `state_dir` nor `plugins_dir` can overlap with any workspace. Default `denied_globs` block `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `id_rsa*`, `id_ed25519*`, `credentials.json`, and `secrets.json`. File edits verify SHA-256 hashes before writing.
- **Git hygiene**: `.gitignore` excludes `config.toml`, `state/`, `bin/`, `tunnel.yml`, `*-token.txt`, `.venv/`, and `demo-workspace/`. Never commit secrets or tokens even to a private repository.
- **Prompt injection caution**: Treat web pages and desktop window content read via `browser_bg` and `desktop_observe` as untrusted input. Avoid exposing directories containing credentials or confidential source code, and review commands carefully when `access_level` is `"project"` or `"full"`.

---

## Disclaimer

- This is an **early-stage experimental personal project**, developed primarily for personal daily use and ongoing iteration. It has **not** undergone long-term stability testing or formal security audits, and behaviors or configuration formats may change without notice.
- Granting `write`, `project`, or `full` access allows the connected model to modify files in authorized workspaces, execute local commands, or interact with authorized browser tabs and desktop windows. Always restrict `[[workspaces]]` to non-sensitive directories, start with `read` access, and review tool actions carefully.
- This software is provided **"AS IS"**, without warranty of any kind, under the [MIT License](LICENSE). You assume full responsibility for any data loss, unintended actions, security issues, or third-party account risks resulting from its use.

---

## License

[MIT](LICENSE)

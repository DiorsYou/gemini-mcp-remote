# pc-remote-mcp

[English](README.md) | 简体中文 | [llms.txt](llms.txt)

基于 Python (`uv`) 与 Manifest V3 Chromium 扩展构建的 Windows 远程 MCP（Model Context Protocol）网关。通过 HTTPS 接入 Google Gemini **Custom apps（自定义应用）**，让 Gemini 在可控权限边界内读写本机代码、运行脱离请求的后台任务、静默操作已手动授权的 Edge / Chrome 后台标签页以及 Windows 非前台 UIA 窗口。

> **项目状态**：本项目为早期实验性个人工具，目前处于个人日常使用并持续迭代阶段，尚未经过长期或大规模稳定性验证。由于涉及本机文件读写与命令执行，使用前请先阅读文末[免责声明](#免责声明)并建议从 `access_level = "read"` 开始试用。

---

## 核心特性

- **27 个内置 MCP 工具与 4 级渐进权限** — 支持 `read` / `write` / `project` / `full` 分级授权，覆盖工作区管理、带 SHA-256 防冲突校验的单文件与批量读写、本地图片读取、只读 Git 检查、VS Code 实时编辑器上下文（`vscode_get_context`）、脱离进程的后台任务、后台浏览器标签页及 Windows UIA 桌面操控。
- **面向长会话加固的 OAuth 2.1** — 完整实现 RFC 9728 / RFC 8414 / RFC 7591（DCR）+ PKCE S256 + 10 分钟一次性配对码；访问令牌有效期 2 小时，配合 5 分钟 `refresh_token` 轮换宽限期，可容忍隧道闪断、多节点并发刷新与网关短暂重启而不掉线，同时跨进程 `pc-remote revoke` 即时生效。
- **本机独占控制面板（`/ui`）** — 仅限回环地址访问 `http://127.0.0.1:18731/ui`，提供一键暂停全部远程调用（Kill Switch）、当前会话内动态切换权限档位（内存生效、重启后恢复 `config.toml` 配置；切到 `full` 时自动启动浏览器桥接）、生成配对码、撤销令牌与实时审计日志查看。
- **后台静默无黑框运行** — 通过当前用户级 Windows 计划任务在 `pythonw.exe` 下无黑框保活；所有工具子进程（`git`、`rg`、PowerShell/cmd 后台任务、`taskkill`、`cloudflared`、Toast 通知）均启用 `CREATE_NO_WINDOW`，使用期间不向桌面弹黑色终端框。
- **全局 `pc-remote` CLI 与双语桌面图形开关** — `install-cli.ps1` 仅暴露 `bin\pc-remote.cmd`（不污染全局 Python/venv），在任意目录执行都能自动发现 `config.toml`；附带可缩放、支持中英一键切换（`EN / 中文`）的全异步 WinForms 桌面开关（`scripts/mcp-switch.ps1`），采用纯用户态进程直接启停（避免安全软件拦截计划任务注册），集成多账号 Gemini 独立侧窗与可自定义列顺序的一键并排工作台。
- **VS Code 伴生扩展（`vscode-extension/`）** — 零依赖纯本地扩展（`scripts/install-vscode.ps1` 一键安装），将当前文件、光标行号、鼠标选中代码、打开的标签页与红线报错静默同步到 `state\vscode_context.json`（零网络/零 API，受工作区沙箱与敏感文件规则双重保护），搭配右侧 Gemini 网页窗口实现“选中即问”。
- **自愈式 Cloudflare 隧道守护** — 自动继承 Windows 系统代理并豁免 `127.0.0.1,localhost,::1`，通过 `--token-file` 传入令牌（避免明文暴露在进程命令行），强制 `--protocol http2 --edge-ip-version 4`，内置进程退避重连守护、Windows Job Object 防孤儿进程清理，以及带时间戳的自动轮转日志。
- **可扩展架构** — 支持 `plugins/` 目录热加载自定义工具，并预留 Windows Child Session 子桌面后端与工作区 `host` 多机路由字段。

---

## 整体架构

```text
Gemini 网页版（gemini.google.com，Custom apps）
        │  公网 HTTPS（OAuth 2.1 DCR + PKCE S256 + 10 分钟一次性配对码）
        ▼
HTTPS 公网穿透（Cloudflare Named Tunnel / Tailscale Funnel / Quick Tunnel）
        │  转发至本机回环 http://127.0.0.1:18731
        ▼
pc-remote-mcp 网关（127.0.0.1:18731，pythonw.exe 无黑框后台运行）
        ├── 工作区、单/批量文件与读图、只读 Git、脱离进程后台任务
        ├── 本机独占控制面板（/ui：Kill Switch 暂停、权限切换、配对码、审计日志）
        ├── Edge / Chrome 后台静音标签页桥接（MV3 扩展 + Native Messaging）
        └── Windows 非前台 UIA 操控 + 后台截图 + 原生 Toast 通知
```

---

## 快速开始

### 环境要求

- Windows 10 / 11
- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/)
- 若新装 Windows 的 PowerShell 阻止运行本地 `.ps1` 脚本，可先执行一次 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`（或在调用脚本时加 `-ExecutionPolicy Bypass`）。

### 1. 克隆、安装依赖并初始化

```powershell
git clone https://github.com/DiorsYou/gemini-mcp-remote.git
cd gemini-mcp-remote

uv sync --extra dev
.\.venv\Scripts\pc-remote.exe init --dir .
.\scripts\install-cli.ps1
```

这会创建 `config.toml`（默认 `access_level = "read"`）、`state\`、`plugins\`、安全演示工作区 `demo-workspace\`，并在 `bin\pc-remote.cmd` 注册用户级全局命令 `pc-remote`（仅将 `bin\` 加入用户 `PATH`，不把 `.venv\Scripts` 暴露到全局）。

新开终端后，可在**任意目录**直接执行 `pc-remote pair` / `pc-remote doctor` / `pc-remote revoke`。未传 `-c` 时，CLI 按以下优先级自动定位 `config.toml`：
1. 显式参数 `--config` / `-c`
2. 环境变量 `PC_REMOTE_CONFIG`
3. 当前工作目录下的 `config.toml`
4. 项目仓库根目录下的 `config.toml`

如需卸载全局命令：`.\scripts\install-cli.ps1 -Uninstall`。

如需授权自己的本地代码目录（除默认 `demo-workspace` 外），在 `config.toml` 中追加 `[[workspaces]]` 配置并重启网关：

```toml
[[workspaces]]
name = "my-project"
path = "C:/path/to/my-project"
host = "local"
```

> **提示**：`pc-remote init` 默认将 `config.toml` 的 `access_level` 设为 `"read"`，建议先验证链路与安全边界无误后再按需提升为 `"write"`、`"project"` 或 `"full"`。

### 2. 配置公网 HTTPS 穿透（三选一）

Gemini Custom apps 要求 MCP 服务地址为公网可访问的 HTTPS 地址。

#### 方案 A：Cloudflare Named Tunnel（自有域名固定地址）
1. 从 [Cloudflare Releases](https://github.com/cloudflare/cloudflared/releases) 下载官方 `cloudflared-windows-amd64.exe` 并保存到 `bin\cloudflared.exe`（通过 `winget install Cloudflare.cloudflared` 安装到系统 `PATH` 同样支持）。
2. 登录 Cloudflare Zero Trust（**Networks → Tunnels**）创建隧道，将公开主机名（如 `mcp.example.com`）指向 `http://127.0.0.1:18731`（Path 留空、Access 保持关闭）。
3. 运行一次下方脚本，粘贴页面生成的 Tunnel Token（自动隐藏输入并仅保存到被 `.gitignore` 排除的 `state\cf-tunnel-token.txt`）验证连通，确认正常后按 `Ctrl+C` 停止前台测试，再进入第 3 步后台启动：
   ```powershell
   .\scripts\start-tunnel-token.ps1
   ```
   若使用本地管理的 `tunnel.yml` 配置文件启动（注意：`install-tasks.ps1` 与 `mcp-switch.ps1` 仅支持 Token 模式隧道）：
   ```yaml
   tunnel: <tunnel-id>
   credentials-file: C:\Users\<你的用户名>\.cloudflared\<tunnel-id>.json
   ingress:
     - hostname: mcp.example.com
       service: http://127.0.0.1:18731
     - service: http_status:404
   ```
   ```powershell
   .\scripts\start-tunnel-cloudflare.ps1 -Config .\tunnel.yml
   ```
4. 在 `config.toml` 中将 `public_url` 设为 `"https://mcp.example.com"`（不带路径、不带末尾斜杠）。

Cloudflare Tunnel 详细配置与 Windows 常见问题（如根证书与系统代理）见 [docs/SETUP_AND_MIGRATION.md](docs/SETUP_AND_MIGRATION.md)。

#### 方案 B：Tailscale Funnel（无自有域名可用，免费固定域名）
1. 安装 Tailscale（`winget install Tailscale.Tailscale`），登录账号并在管理后台开启 **MagicDNS** 与 **HTTPS / Funnel**。
2. 启动穿透（由 Tailscale 后台服务持久化保持运行）：
   ```powershell
   .\scripts\start-tunnel-tailscale.ps1 -Port 18731
   ```
3. 将输出的 `https://<主机名>.<tailnet>.ts.net` 填入 `config.toml` 的 `public_url`。

#### 方案 C：Cloudflare Quick Tunnel（仅适合临时测试）
> 需要已准备 `cloudflared`（`bin\cloudflared.exe` 或位于 `PATH`）。每次重启都会分配新的随机域名，导致已有 OAuth 绑定失效。

使用一键联调脚本（自动继承系统代理并强制 HTTP/2 启动 Quick Tunnel、生成配对码并启动网关）：

```powershell
.\scripts\quick-demo.ps1
```

或单独启动 Quick Tunnel，并将输出的 `https://<随机子域>.trycloudflare.com` 填入 `config.toml` 的 `public_url`：

```powershell
.\scripts\start-tunnel-quick.ps1 -Port 18731
```

### 3. 启动网关与隧道

按使用习惯任选其一：

- **桌面一键图形开关（按需随时启停，无需注册计划任务）：**
  ```powershell
  .\scripts\mcp-switch.ps1 -CreateShortcut
  # 也可同时在桌面建一个独立的“一键并排工作台”图标：
  .\scripts\mcp-switch.ps1 -CreateShortcut -CreateWorkspaceShortcut
  ```
  在桌面生成无黑框快捷方式，双击弹出可缩放、单实例的 WinForms 面板（内置**中 / 英双语一键切换**，默认跟随系统语言，也支持 `-Lang zh|en`）：以纯用户态后台进程一键启停网关与 Cloudflare 隧道（关闭开关窗口后服务仍保持后台运行，不触发安全软件对计划任务的拦截），集成 Chrome/Edge Gemini 独立侧窗（支持 `/u/0`–`/u/9` 多账号选择）、**一键并排工作台**（内置 VS Code + Gemini、浏览器 + Gemini 刷题、浏览器 + VS Code、三列工作台 4 种预设，支持自由调整每列窗口与一键左右对调、可调分屏比例，以及可选**联动铺满开关**——开启后拖动窗口交界边自动贴满全屏，关闭任意一个窗口自动结束联动；关闭开关则保持完全自由拖动）、打开 `/ui`、生成配对码和公网自检。
- **Windows 计划任务后台自启（无黑框、普通用户权限）：**
  ```powershell
  .\scripts\install-tasks.ps1
  # 卸载计划任务：
  .\scripts\install-tasks.ps1 -Unregister
  ```
  自动注册 `PC Remote MCP Gateway`（若检测到 `state\cf-tunnel-token.txt` 以及 `bin\cloudflared.exe` 或 `PATH` 中的 `cloudflared`，同时注册 `PC Remote MCP Tunnel`），带时间戳日志输出至 `state\gateway.log` 与 `state\tunnel.log`。
- **前台终端运行（适合排查调试）：**
  ```powershell
  .\scripts\start-gateway.ps1
  ```

### 4. 接入 Gemini 网页版

1. 打开 [https://gemini.google.com/apps](https://gemini.google.com/apps) → **Custom apps → Add a custom app**。
2. 填写连接信息：
   - **名称**：`PC Remote MCP`
   - **地址**：`https://<你的公网域名>/mcp`
   - Client ID / Client Secret 留空（自动走 OAuth 2.1 DCR）。
3. 跳转到 `/authorize` 授权页时，在任意终端生成 10 分钟一次性配对码（也可打开 `http://127.0.0.1:18731/ui` 点击按钮生成）：
   ```powershell
   pc-remote pair
   ```
4. 将配对码填入网页授权框即可完成绑定。
5. *（可选）* 上传 `skills\pc-remote-mcp-control` 文件夹作为 Gemini 技能（或将 `skills\gemini-pc-remote-control.md` 设为自定义指令）。
6. 随时一键撤销全部 OAuth 令牌与配对码：
   ```powershell
   pc-remote revoke
   ```

---

## 可选：安装 VS Code 实时上下文伴生扩展（`read` 权限即可用）

将 VS Code 当前文件、光标行号、鼠标选中代码与报错同步到本地网关，配合分屏的 Gemini 网页窗口实现侧边栏式开发与代码讲解（仅使用 Gemini 网页订阅，无需单独配置 API 额度）。

1. 运行一键安装脚本（零 Node/npm/vsce 依赖，自动打包 `.vsix` 并注册到 VS Code）：
   ```powershell
   .\scripts\install-vscode.ps1
   # 卸载：
   .\scripts\install-vscode.ps1 -Uninstall
   ```
2. 重新加载 VS Code（`Ctrl+Shift+P` → `Developer: Reload Window`），右下角出现 `MCP Sync` 状态栏图标即生效（点击可随时暂停/恢复）。
3. 在桌面开关点击 **「Gemini 侧窗」**（或在 PowerShell 运行 `Start-Process chrome --app=https://gemini.google.com/app`），把无地址栏的清爽 Gemini 独立窗口贴在 VS Code 右侧。
4. **直接问，或右键一键引用**：在 VS Code 划选代码后（每 250ms 自动同步）可以直接在右边口头提问，也可以在代码区右键选 **「MCP: 引用选中代码到 Gemini」**，或在左侧文件树右键文件/目录选 **「MCP: 引用此文件/目录到 Gemini」**，复制 `@文件:行号` 引用后粘贴到右侧 Gemini 窗口即可（也保留快捷键 `Ctrl+Alt+G`）。
   - 纯本地写入 `state\vscode_context.json`，零联网、零 Cookie、零 API；
   - 扩展端在本地屏蔽内置默认敏感文件名规则，网关端在返回 MCP 响应前统一执行 `config.toml` 中的 `denied_globs` 与已授权 `[[workspaces]]` 边界校验，工作区外的文件绝不会暴露给远程客户端（请确保项目目录已加入 `config.toml` 的 `[[workspaces]]` 并重启网关，见第 1 步）。

---

## 可选：安装 Edge / Chrome 后台静音扩展（需 `full` 权限）

1. 在日常浏览器打开 `edge://extensions` 或 `chrome://extensions`，开启**开发者模式**，点击**加载已解压的扩展程序**并选择 `chrome-extension\`。
2. 复制扩展卡片下的 32 位小写 ID，注册 Native Messaging 桥接（写入当前用户 HKCU，无需管理员权限）：
   ```powershell
   .\scripts\register-chrome.ps1 -ExtensionId <32位ID> -Browser Both
   ```
   `-Browser` 支持 `Both`（默认）、`Edge`、`Chrome`；仅在使用自定义 `state_dir` 时需要传 `-StateDir <路径>`（默认使用 `<仓库>\state`）；卸载加 `-Unregister`。
3. 确保网关处于 `full` 权限（在 `config.toml` 中设置 `access_level = "full"` 并重启网关，或在 `http://127.0.0.1:18731/ui` 动态切换为 `full`，切到 `full` 时会自动启动本地浏览器桥接；通过 `/ui` 切换的权限重启后会恢复为 `config.toml` 中的值）。
4. 打开希望 AI 协助的 HTTPS 网站，点击右上角扩展图标 → **「允许当前网站并连接」**。
   - 不申请 `cookies`、`history`、`debugger` 权限；
   - 仅操作后台静音标签页，自动跳过密码、一次性验证码（OTP）与支付输入框；
   - 手动切回该标签页即立刻交还控制权。

---

## 工具列表与权限等级

权限等级逐级包含：`read` < `write` < `project` < `full`。

| 权限等级 | 分类 | 工具 |
| :--- | :--- | :--- |
| `read` | 系统与工作区 | `session_bootstrap`、`pc_doctor`、`system_stats`、`workspace_list` |
| `read` | 文件读取与搜索 | `file_list`、`file_read`、`file_glob`、`file_search`、`file_batch_read`、`file_read_image` |
| `read` | 只读 Git | `git_status`、`git_diff`、`git_log` |
| `read` | 编辑器上下文 | `vscode_get_context` |
| `write` | 系统 | `notify_user` |
| `write` | 文件编辑与写入 | `file_edit`、`file_write`、`file_batch_edit` |
| `project` | 后台任务 | `job_run`、`job_list`、`job_logs`、`job_cancel` |
| `full` | 工作区、浏览器与桌面 | `workspace_register`、`browser_bg`、`desktop_lease`、`desktop_observe`、`desktop_act` |

全部工具均标注了准确的 MCP `annotations`（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint`），减少只读调用被误判为高危操作而反复弹确认框。

---

## CLI 与脚本速查

### `pc-remote` 命令

| 命令 | 说明 |
| :--- | :--- |
| `pc-remote init --dir <路径>` | 初始化 `config.toml`、`state\`、`plugins\` 与 `demo-workspace\` |
| `pc-remote serve` | 启动本地 Streamable HTTP MCP + OAuth 网关 |
| `pc-remote pair [--ttl 600]` | 生成一次性 OAuth 配对码（默认 10 分钟有效，错 5 次作废） |
| `pc-remote revoke` | 立即撤销全部已发放令牌、授权码与配对码 |
| `pc-remote doctor` | 以 JSON 输出环境、工作区、UIA、桥接与工具自检结果 |

### PowerShell 脚本（`scripts\`）

| 脚本 | 用途 |
| :--- | :--- |
| `install-cli.ps1` | 注册 / 卸载（`-Uninstall`）全局 `pc-remote` 命令 |
| `install-vscode.ps1` | 安装 / 卸载（`-Uninstall`）本地 VS Code 上下文同步伴生扩展 |
| `install-tasks.ps1` | 注册 / 卸载（`-Unregister`）登录后无黑框自启与保活计划任务 |
| `mcp-switch.ps1` | 中英双语可缩放全异步 WinForms 桌面开关（`-CreateShortcut`、`-CreateWorkspaceShortcut`、`-Lang zh\|en`；纯用户态启停、多账号 Gemini 侧窗与可自由换序的一键并排工作台） |
| `start-gateway.ps1` | 前台启动本地网关 |
| `start-tunnel-token.ps1` | 使用 Cloudflare Dashboard Token 启动固定隧道（`-ResetToken` 重置） |
| `start-tunnel-cloudflare.ps1` | 使用 `tunnel.yml` 启动 Cloudflare 隧道 |
| `start-tunnel-tailscale.ps1` | 启动 Tailscale Funnel 穿透 |
| `start-tunnel-quick.ps1` | 启动临时 Cloudflare Quick Tunnel |
| `quick-demo.ps1` | 一键联调脚本（Quick Tunnel + 配对码 + 网关） |
| `register-chrome.ps1` | 注册 / 卸载（`-Unregister`）Edge/Chrome Native Messaging 桥接 |
| `selftest.ps1` | 一键端到端体检：`doctor`、`/healthz`、公网 OAuth 元数据、桥接与计划任务 |

---

## 目录结构与扩展方式

```text
.
├── config.example.toml              # 配置模板（初始化时复制为 config.toml）
├── src/pc_remote/
│   ├── config.py                    # 权限层级（read/write/project/full）与配置校验
│   ├── security.py                  # 路径沙箱、敏感文件屏蔽、SHA-256 校验、审计日志
│   ├── auth.py                      # OAuth 2.1（DCR、PKCE S256、2h TTL、5m 刷新宽限期）
│   ├── mcp_server.py                # Streamable HTTP MCP 网关与插件加载器
│   ├── local_ui.py                  # 仅本机可访的 /ui 控制面板与 Kill Switch
│   ├── native_host.py               # Python 版 Chrome/Edge Native Messaging 转发器
│   ├── _gateway_runner.py           # 无黑框网关启动器（含日志轮转）
│   ├── _tunnel_runner.py            # 无黑框 IPv4 Cloudflare 隧道退避自愈守护
│   ├── _job_runner.py               # 脱离请求的后台命令执行器
│   ├── _desktop_tile.py             # DPI/DWM 像素级一键并排工作台与联动铺满守护
│   ├── cli.py                       # CLI 入口与 config.toml 自动发现
│   └── tools/
│       ├── workspace.py             # 工作区注册与列表（预留多机 host 字段）
│       ├── files.py                 # 单/批量读写与编辑、搜索、Glob、读图
│       ├── git_tools.py             # 只读 git status / diff / log
│       ├── editor_context.py        # 受工作区沙箱保护的 VS Code 实时上下文读取器
│       ├── jobs.py                  # 后台任务（run / list / logs / cancel）
│       ├── browser_bridge.py        # 受鉴权回环 TCP 扩展桥接
│       ├── desktop_win.py           # 非前台 Windows UIA 操控与截图
│       └── system.py                # session_bootstrap、pc_doctor、system_stats、notify_user
├── chrome-extension/                # Edge / Chrome MV3 扩展源码
├── vscode-extension/                # 零依赖本地 VS Code 上下文同步伴生扩展
├── plugins/                         # 自定义插件目录（参考 _example_plugin.py）
├── scripts/                         # 安装、穿透、全局 CLI、自启任务、图形开关与自检脚本
├── skills/                          # Gemini 技能包（pc-remote-mcp-control/SKILL.md）
├── docs/                            # Cloudflare 部署与换机迁移文档
└── tests/                           # 单元测试与端到端 OAuth/MCP 测试
```

### 扩展点

- **新增自定义工具**：在 `plugins/` 放置 `*.py` 并实现 `register_tools(registry, ctx)`，重启网关即自动加载。
- **Windows Child Session 子桌面**：实现 `DesktopBackend` 子类并注册到 `ctx.desktop.backends["child"]`。
- **多机路由**：基于 `[[workspaces]]` 预留的 `host` 字段扩展路由层即可。

---

## 测试与体检

```powershell
# 运行全部自动化测试
.\.venv\Scripts\pytest.exe -v

# 一键端到端体检
.\scripts\selftest.ps1 -PublicUrl https://<你的公网域名>
```

---

## 安全边界

- **强制回环监听与 Host 白名单**：网关仅允许监听 `127.0.0.1` / `localhost` / `::1`，并校验 HTTP `Host` 请求头防御 DNS Rebinding。
- **OAuth 令牌不落盘明文**：OAuth 访问令牌、刷新令牌、授权码与配对码仅以 SHA-256 摘要保存在 `state\oauth_state.json`；配对码单次有效、10 分钟过期、连续输错 5 次自动作废。Cloudflare 隧道令牌（`state\cf-tunnel-token.txt`，由 `cloudflared` 通过 `--token-file` 读取而不暴露在命令行参数中）与临时浏览器桥接凭证（`state\browser_bridge.json`）仅保存在被 `.gitignore` 排除的本机 `state\` 目录中。
- **本机 `/ui` 严格隔离**：`/ui` 与 `/api/local/*` 拒收任何携带反向代理头（`cf-connecting-ip`、`x-forwarded-for` 等）的请求，写操作额外要求 `X-PC-Remote-UI: 1` 请求头与回环 `Origin` 防御本地 CSRF。
- **工作区与文件防护**：严禁 `state_dir` 或 `plugins_dir` 与工作区相互包含；默认 `denied_globs` 屏蔽 `.env`、`.env.*`、`*.pem`、`*.key`、`*.pfx`、`*.p12`、`id_rsa*`、`id_ed25519*`、`credentials.json`、`secrets.json`；文件编辑前强制核验 SHA-256 哈希防止覆写并发修改。
- **Git 忽略规则**：`.gitignore` 默认排除 `config.toml`、`state/`、`bin/`、`tunnel.yml`、`*-token.txt`、`.venv/` 与 `demo-workspace/`，切勿将任何令牌或密钥提交至仓库。
- **提示词注入风险**：`browser_bg` 与 `desktop_observe` 读取的网页或窗口内容均属于不可信外部输入；避免共享存放密钥或机密代码的目录，在 `access_level = "project"` 或 `"full"` 下执行命令前请核对确认弹窗内容。

---

## 免责声明

- 本项目为**早期实验性个人项目**，目前以作者个人日常自用与持续迭代为主，**尚未经过长期稳定性验证或专业安全审计**，功能细节与配置结构可能会随时调整。
- 开启 `write`、`project` 或 `full` 权限后，所连接的 AI 可修改已授权工作区内的文件、执行本机命令或操作已授权的浏览器标签页与桌面窗口。请仅授权非敏感目录，建议首次使用先设为 `read` 权限，并在执行敏感操作前仔细核对。
- 本软件按 [MIT License](LICENSE) 以**“现状（AS IS）”**提供，不作任何明示或暗示担保；使用本工具所产生的任何数据丢失、误操作、安全风险或第三方服务账号风险均由使用者自行承担。

---

## 开源协议

[MIT](LICENSE)

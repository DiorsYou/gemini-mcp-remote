# Cloudflare + Windows + Edge + Gemini 完整配置与换机迁移记录

> 安全说明：本文档**不包含任何 Token、密钥或配对码**。Tunnel Token（`state/cf-tunnel-token.txt`）、OAuth 状态（`state/oauth_state.json`）与本机配置文件（`config.toml`）均已在 `.gitignore` 中排除，换机时按下方步骤重新填入即可。

## 一、整体架构

```text
Gemini 网页版（gemini.google.com，支持 Task 模式）
        │  公网 HTTPS（OAuth 2.1 DCR + PKCE S256 + 10 分钟一次性配对码）
        ▼
Cloudflare 边缘节点（https://mcp.<你的域名>/mcp）
        │  Cloudflare Tunnel（HTTP/2，免费固定域名，自动 HTTPS 证书，无 429 限流）
        ▼
本机 cloudflared.exe（计划任务 PC Remote MCP Tunnel，无黑框静默保活）
        │  转发至本机回环 http://127.0.0.1:18731
        ▼
本机 pc-remote-mcp 网关（计划任务 PC Remote MCP Gateway，无黑框静默保活）
        ├── 代码工作区读写改搜 + 批量读写 + 只读 Git + 读图 + 脱离进程长任务（26 工具）
        ├── 本机独占控制面板 /ui（Kill Switch 暂停、切权限、生成配对码、实时审计日志）
        ├── Edge / Chrome 后台静音标签页扩展（browser_bg，full）
        └── Windows 非前台 UIA 操控 + Base64 JPEG 截图 + Toast 通知（desktop_* / notify_user）
```

## 二、本次实测踩坑与已固化的解法

1. **为什么不用 Cloudflare Quick Tunnel（`trycloudflare.com`）？**
   - 免费临时地址每次重启变化，导致 OAuth 绑定失效；且共享出口 IP 或云厂商 ASN 网段极易触发 `status 429` 限流。
   - **解法**：买一个自有域名（如 `.com` / `.dev`）直接买在 **Cloudflare Registrar**，使用正式 Named Tunnel（`run --token`），域名永久固定、免手写 `tunnel.yml`、无 `429`。
2. **Windows 报 `x509: certificate signed by unknown authority`（缺少 GTS 根证书）**
   - 若新 PC 的 Windows 根证书库缺少 Google Trust Services (`GTS Root R1–R4`)，以管理员 PowerShell 执行微软官方同步命令：
     ```powershell
     certutil -generateSSTFromWU C:\Windows\Temp\roots.sst
     certutil -addstore -f root C:\Windows\Temp\roots.sst
     Remove-Item C:\Windows\Temp\roots.sst
     ```
3. **`v2rayN` 等系统代理兼容**
   - `_tunnel_runner.py` 与 `start-tunnel-token.ps1` 自动读取 Windows 注册表系统代理并豁免 `127.0.0.1,localhost,::1`，默认强制 `--protocol http2` 提高国内网络稳定性。若未来切到 TUN 模式，`127.0.0.1` 回环转发同样不受影响。
4. **`pythonw.exe` 无黑框运行导致 `uvicorn` 崩溃**
   - Windows 下 `pythonw.exe` 的 `sys.stdout` / `sys.stderr` 为 `None`，会触发 `uvicorn` 日志颜色检测报错。
   - **解法**：计划任务改由 `pc_remote._gateway_runner` 启动，将输出定向到 `state\gateway.log`（隧道日志在 `state\tunnel.log`）。
5. **Gemini 网页端频繁弹确认框 & Skill 上传格式**
   - 已在 `tools/__init__.py`、`mcp_server.py`、`jobs.py`、`desktop_win.py` 补齐准确的 MCP `annotations`（只读工具标 `readOnlyHint: true, destructiveHint: false`）。
   - Gemini 上传技能要求**独立文件夹内包含名为 `SKILL.md` 的文件且 `name` 为 kebab-case**，现成目录：`skills\pc-remote-mcp-control\SKILL.md`。
   - 目前自定义 MCP 连接器在 **`gemini.google.com` 网页版（电脑或手机浏览器）** 最完整稳定；手机原生 Gemini App 可能出现不同步或无法显示入口的情况。
6. **Edge 浏览器后台扩展**
   - Edge 与 Chrome 同为 Chromium 内核，扩展源码零修改通用；`scripts/register-chrome.ps1` 已支持 `-Browser Edge / Chrome / Both`（默认 `Both`）。
7. **长对话防掉线加固（OAuth 刷新宽限期 + 隧道自愈）**
   - `auth.py` 将 `ACCESS_TOKEN_TTL_SEC` 设为 **2 小时（`7200s`）** 降低高频刷新压力（撤权仍即时生效），并在 `rotate_refresh_token()` 引入 **5 分钟宽限期（`REFRESH_ROTATION_GRACE_SEC = 300`）**：隧道闪断丢包、Google 多节点并发刷新或网关短暂重启时重复提交旧 `refresh_token` 会幂等恢复而不再触发 `400 invalid_grant` 掉线，同时绝不向磁盘写入明文令牌且跨进程 `pc-remote revoke` 即时生效。
   - `_tunnel_runner.py` 与 `start-tunnel-token.ps1` 默认开启 `--edge-ip-version 4`（避免无公网 IPv6 网络上无效 IPv6 退避重试）与进程内退避自愈守护 + Windows Job Object 防止遗留孤儿进程；`gateway.log` 已开启本地时间戳并支持超限自动轮转。

## 三、换新 PC 的 5 分钟复刻清单

假设新电脑是 Windows 10/11（推荐放到非 C 盘，例如 `D:\gemini-mcp-remote`）：

1. **拉取仓库、装依赖并注册全局命令**
   ```powershell
   git clone <你的仓库地址> D:\gemini-mcp-remote
   cd D:\gemini-mcp-remote
   uv sync --extra dev
   .\.venv\Scripts\pc-remote.exe init --dir D:\gemini-mcp-remote
   .\scripts\install-cli.ps1
   ```
   > 注册完成后（新开终端生效），在**任意目录**都可以直接运行 `pc-remote pair` / `pc-remote doctor` / `pc-remote revoke`，无需先 `cd` 进项目目录；程序会自动按 `-c` → `PC_REMOTE_CONFIG` → 当前目录 `config.toml` → 仓库根目录 `config.toml` 的顺序定位配置。
2. **下载官方 `cloudflared.exe` 到 `bin\cloudflared.exe`**
   - 从 Cloudflare 官方 GitHub Releases 下载 `cloudflared-windows-amd64.exe`，重命名为 `bin\cloudflared.exe`（可用 `Get-AuthenticodeSignature` 核验 Cloudflare 签名）。
3. **编辑 `config.toml`**
   - 填写你的 `public_url`（例如 `"https://mcp.example.com"`，不带末尾斜杠）。
   - 首次测试建议先设 `access_level = "read"`，跑通后再改 `"full"`。
4. **复用或新建 Cloudflare 隧道**
   - 登录 Cloudflare Zero Trust → Networks → Tunnels：
     - **同域名替换旧 PC**：停掉旧 PC 的隧道，在现有隧道点 **Add a replica / 概述** 获取 Token（或新建一条隧道并把 Public Hostname `mcp.<域名>` 指向 `http://127.0.0.1:18731`，`路径` 留空、`Access` 保持默认关闭）。
   - 运行一次 `.\scripts\start-tunnel-token.ps1` 粘贴 Token 保存至本地 `state\cf-tunnel-token.txt`。
5. **注册开机静默自启并验证公网**
   ```powershell
   .\scripts\install-tasks.ps1
   .\scripts\selftest.ps1 -PublicUrl https://mcp.<你的域名>
   ```
   确认 `https://mcp.<你的域名>/healthz` 返回 `200 OK`。
6. **接入 Gemini 网页端**
   - 打开 `https://gemini.google.com/apps` → Custom apps → Add a custom app → 填 `https://mcp.<你的域名>/mcp`（客户端 ID/密钥留空）。
   - 在任意目录运行 `pc-remote pair`（或打开本机控制台 `http://127.0.0.1:18731/ui` 点击「生成 10 分钟配对码」）获取一次性配对码并完成授权。
   - 上传 `skills\pc-remote-mcp-control` 文件夹作为 Gemini 技能。
7. **（可选）注册 Edge/Chrome 后台扩展**
   - 在 `edge://extensions`（或 `chrome://extensions`）开启开发者模式，加载 `chrome-extension\` 文件夹，复制 32 位 ID：
     ```powershell
     .\scripts\register-chrome.ps1 -ExtensionId <32位ID> -Browser Both -StateDir D:\gemini-mcp-remote\state
     ```

## 四、常用运维命令

```powershell
# 注册 / 卸载全局 `pc-remote` 命令（只暴露 bin\pc-remote.cmd，不污染全局 Python）
.\scripts\install-cli.ps1
.\scripts\install-cli.ps1 -Uninstall

# 在任意目录生成新的 10 分钟一次性配对码（也支持本机浏览器打开 http://127.0.0.1:18731/ui 一键生成）
pc-remote pair

# 在任意目录执行环境与工作区自检
pc-remote doctor

# 在任意目录撤销全部 Gemini OAuth 授权令牌
pc-remote revoke

# 查看自启任务状态
Get-ScheduledTask -TaskName 'PC Remote MCP*'

# 卸载自启任务
.\scripts\install-tasks.ps1 -Unregister

# 运行自动化测试
.\.venv\Scripts\pytest.exe -v

# 在桌面创建图形开关快捷方式（零依赖 WinForms，全异步不阻塞 UI，一键启停）
.\scripts\mcp-switch.ps1 -CreateShortcut
```

## 五、安全提醒

- **绝对不要提交** `state/`、`config.toml`、`cf-tunnel-token.txt`、`tunnel.yml` 到 Git。
- 如怀疑 Token 或配对码泄露：立即在 Cloudflare Zero Trust **轮换/删除该隧道**，并在本机执行 `pc-remote revoke`。
- 若将权限设为 `full`，`job_run` 拥有当前 Windows 账户执行权限，在 Gemini 确认弹窗前请核对命令内容。

#Requires -Version 5.1
<#
.SYNOPSIS
  一键端到端体检脚本：本地端口、健康状态、公网 OAuth 元数据、Chrome 桥接与 pc-remote doctor。
#>
[CmdletBinding()]
param(
    [string]$Config,
    [string]$PublicUrl
)

$ErrorActionPreference = 'Continue'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $Config) { $Config = Join-Path $root 'config.toml' }
$exe = Join-Path $root '.venv\Scripts\pc-remote.exe'

Write-Host '=== 1. 本机能力自检 (pc-remote doctor) ===' -ForegroundColor Cyan
if (Test-Path -LiteralPath $exe -PathType Leaf) {
    & $exe doctor --config $Config
} else {
    Write-Warning "未找到 $exe，请先执行 uv sync --extra dev"
}

Write-Host "`n=== 2. 网关本地健康检查 ===" -ForegroundColor Cyan
try {
    $health = Invoke-RestMethod 'http://127.0.0.1:18731/healthz' -TimeoutSec 5
    $health | ConvertTo-Json -Depth 5
} catch {
    Write-Warning "127.0.0.1:18731 未响应（网关可能尚未启动）"
}

if ($PublicUrl) {
    Write-Host "`n=== 3. 公网 HTTPS OAuth 元数据探测 ===" -ForegroundColor Cyan
    $u = $PublicUrl.TrimEnd('/')
    try {
        $meta = Invoke-RestMethod "$u/.well-known/oauth-protected-resource/mcp" -TimeoutSec 10
        $meta | ConvertTo-Json -Compress
    } catch {
        Write-Warning "公网探测失败: $_"
    }
}

Write-Host "`n=== 4. Chrome Native Messaging 注册检查 ===" -ForegroundColor Cyan
$nmKey = 'HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.pc_remote_mcp.browser'
if (Test-Path -LiteralPath $nmKey) {
    Write-Host (Get-ItemProperty -LiteralPath $nmKey).'(default)' -ForegroundColor Green
} else {
    Write-Warning "尚未注册 Chrome 后台桥接（如需要操控浏览器，请运行 .\scripts\register-chrome.ps1）"
}

Write-Host "`n=== 5. Windows 计划任务检查 ===" -ForegroundColor Cyan
Get-ScheduledTask -TaskName 'PC Remote MCP*' -ErrorAction SilentlyContinue | Select-Object TaskName, State

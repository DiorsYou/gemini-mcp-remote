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
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (-not $Config) { $Config = Join-Path $root 'config.toml' }
$exe = Join-Path $root '.venv\Scripts\pc-remote.exe'

$listenPort = 18731
$cfgPublicUrl = ''
$hasConfig = Test-Path -LiteralPath $Config -PathType Leaf
if ($hasConfig) {
    $cfgText = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($cfgText -match '(?m)^\s*listen_port\s*=\s*(\d+)') {
        $listenPort = [int]$Matches[1]
    }
    if ($cfgText -match '(?m)^\s*public_url\s*=\s*["'']([^"'']+)["'']') {
        $cfgPublicUrl = $Matches[1].TrimEnd('/')
    }
}
if (-not $PublicUrl -and $cfgPublicUrl -and $cfgPublicUrl -match '^https://') {
    $PublicUrl = $cfgPublicUrl
}

Write-Host '=== 1. 本机能力自检 (pc-remote doctor) ===' -ForegroundColor Cyan
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    Write-Warning "未找到 $exe，请先执行 uv sync --extra dev"
} elseif (-not $hasConfig) {
    Write-Warning "未找到配置文件 $Config，请先执行 pc-remote init --dir `"$root`""
} else {
    & $exe doctor --config $Config
}

Write-Host "`n=== 2. 网关本地健康检查 ===" -ForegroundColor Cyan
try {
    $health = Invoke-RestMethod "http://127.0.0.1:$listenPort/healthz" -TimeoutSec 5
    $health | ConvertTo-Json -Depth 5
} catch {
    Write-Warning "127.0.0.1:$listenPort 未响应（网关可能尚未启动）"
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

Write-Host "`n=== 4. 浏览器与 VS Code 扩展检查 ===" -ForegroundColor Cyan
$chromeKey = 'HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.pc_remote_mcp.browser'
$edgeKey = 'HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.pc_remote_mcp.browser'
$hasBrowser = $false
if (Test-Path -LiteralPath $chromeKey) {
    Write-Host "Chrome 后台桥接: $((Get-ItemProperty -LiteralPath $chromeKey).'(default)')" -ForegroundColor Green
    $hasBrowser = $true
}
if (Test-Path -LiteralPath $edgeKey) {
    Write-Host "Edge 后台桥接:   $((Get-ItemProperty -LiteralPath $edgeKey).'(default)')" -ForegroundColor Green
    $hasBrowser = $true
}
if (-not $hasBrowser) {
    Write-Host '浏览器后台桥接：未注册（可选，需要操控标签页时运行 .\scripts\register-chrome.ps1）' -ForegroundColor DarkGray
}
$vsExt = Get-ChildItem (Join-Path $env:USERPROFILE '.vscode\extensions') -Directory -Filter 'pc-remote-mcp.pc-remote-mcp-vscode-*' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($vsExt) {
    Write-Host "VS Code 伴生扩展: 已安装 ($($vsExt.Name))" -ForegroundColor Green
} else {
    Write-Host 'VS Code 伴生扩展：未安装（可选，运行 .\scripts\install-vscode.ps1 安装）' -ForegroundColor DarkGray
}

Write-Host "`n=== 5. 后台进程与计划任务检查 ===" -ForegroundColor Cyan
$localCf = Join-Path $root 'bin\cloudflared.exe'
$cfBin = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
    $localCf
} else {
    $foundCf = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($foundCf) { $foundCf.Source } else { $null }
}
$procs = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='cloudflared.exe' OR Name='pc-remote.exe'" -ErrorAction SilentlyContinue | Where-Object {
    ($cfBin -and $_.ExecutablePath -and ($_.ExecutablePath -ieq $cfBin)) -or
    ($_.CommandLine -like '*pc_remote._gateway_runner*') -or
    ($_.CommandLine -like '*pc_remote._tunnel_runner*') -or
    ($_.CommandLine -like '*pc_remote.cli*serve*') -or
    ($_.CommandLine -like '*pc-remote*serve*')
})
if ($procs.Count -gt 0) {
    $procs | Select-Object ProcessId, Name | Format-Table -AutoSize
} else {
    Write-Warning '未检测到正在运行的网关或隧道后台进程'
}

$tasks = @(Get-ScheduledTask -TaskName 'PC Remote MCP*' -ErrorAction SilentlyContinue)
if ($tasks.Count -gt 0) {
    $tasks | Select-Object TaskName, State | Format-Table -AutoSize
} else {
    Write-Host '计划任务：未注册（使用桌面开关纯用户态模式启动时属正常现象）' -ForegroundColor DarkGray
}

Write-Host "`n=== 自检完成（可直接关闭此窗口）===" -ForegroundColor Green

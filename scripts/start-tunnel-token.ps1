#Requires -Version 5.1
<#
.SYNOPSIS
  使用 Cloudflare Dashboard 生成的 Tunnel Token 启动固定隧道（无需安装 MSI、无需管理员权限）。
  首次运行会安全提示粘贴 eyJ... 开头的 Token，并仅保存在本机 state\cf-tunnel-token.txt 供后续复用。
#>
[CmdletBinding()]
param(
    [ValidateSet('auto','http2','quic')][string]$Protocol = 'http2',
    [ValidateSet('4','6','auto')][string]$EdgeIpVersion = '4',
    [switch]$ResetToken,
    [switch]$NoProxy
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$localCf = Join-Path $root 'bin\cloudflared.exe'
$cfPath = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
    $localCf
} else {
    $found = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($found) { $found.Source } else { $null }
}
if (-not $cfPath) { throw "未找到 cloudflared.exe，期望路径：$localCf" }

$stateDir = Join-Path $root 'state'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$tokenFile = Join-Path $stateDir 'cf-tunnel-token.txt'

if ($ResetToken -and (Test-Path -LiteralPath $tokenFile)) {
    Remove-Item -LiteralPath $tokenFile -Force
}

$token = $null
if (Test-Path -LiteralPath $tokenFile -PathType Leaf) {
    $token = (Get-Content -LiteralPath $tokenFile -Raw).Trim()
}

if (-not $token) {
    Write-Host "请粘贴 Cloudflare 页面第 4 步命令里 eyJ... 开头的那段 Tunnel Token（或整行命令，脚本会自动提取）：" -ForegroundColor Cyan
    $sec = Read-Host "Tunnel Token（输入隐藏）" -AsSecureString
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        $raw = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr).Trim()
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if ($raw -match 'eyJ[A-Za-z0-9._\-]+=*') {
        $token = $Matches[0]
    } else {
        throw "未识别到 eyJ... 开头的有效 Token，请重新复制再试。"
    }
    [IO.File]::WriteAllText($tokenFile, $token, [Text.UTF8Encoding]::new($false))
    Write-Host "已保存到本机：$tokenFile（切勿分享此文件，以后重跑不用再粘）" -ForegroundColor Green
}

if ($NoProxy) {
    Remove-Item Env:HTTPS_PROXY, Env:HTTP_PROXY, Env:ALL_PROXY -ErrorAction SilentlyContinue
    Write-Host "已按 -NoProxy 直连 Cloudflare 边缘节点" -ForegroundColor DarkGray
} else {
    $inet = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
    if ($inet -and $inet.ProxyEnable -eq 1 -and $inet.ProxyServer -and -not $env:HTTPS_PROXY) {
        $psrv = [string]$inet.ProxyServer
        if ($psrv -notmatch '://') { $psrv = "http://$psrv" }
        $env:HTTPS_PROXY = $psrv
        $env:HTTP_PROXY = $psrv
        $env:NO_PROXY = '127.0.0.1,localhost,::1'
        Write-Host "已自动继承系统代理 ($psrv)，并豁免 127.0.0.1/localhost" -ForegroundColor DarkGray
    }
}

$cfArgs = @('tunnel', '--no-autoupdate')
if ($Protocol -ne 'auto') { $cfArgs += @('--protocol', $Protocol) }
$cfArgs += @('--edge-ip-version', $EdgeIpVersion, '--grace-period', '10s', 'run', '--token', $token)

Write-Host "正在启动 Cloudflare 固定隧道 (protocol=$Protocol, edge-ip-version=$EdgeIpVersion)... 按 Ctrl+C 停止。" -ForegroundColor Cyan
& $cfPath @cfArgs

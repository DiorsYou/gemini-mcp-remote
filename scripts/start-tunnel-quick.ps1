#Requires -Version 5.1
<#
.SYNOPSIS
  使用 Cloudflare Quick Tunnel 零注册临时体验公网 HTTPS（每次重启域名会变化，仅适合测试）。
#>
[CmdletBinding()]
param(
    [int]$Port = 18731
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$localCf = Join-Path $root 'bin\cloudflared.exe'
$cfPath = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
    $localCf
} else {
    $found = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($found) { $found.Source } else { $null }
}
if (-not $cfPath) {
    Write-Host "未检测到 cloudflared，请先安装或放到 $localCf" -ForegroundColor Yellow
    exit 1
}
Write-Host "启动 Cloudflare Quick Tunnel -> http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host "注意：记下输出里的 https://xxxx.trycloudflare.com 域名，填进 config.toml 的 public_url 后重启网关。" -ForegroundColor Yellow
& $cfPath tunnel --url "http://127.0.0.1:$Port"

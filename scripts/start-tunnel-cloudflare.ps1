#Requires -Version 5.1
<#
.SYNOPSIS
  使用自有域名的 Cloudflare Tunnel（固定域名 + 免费 HTTPS，长期使用最推荐）。
#>
[CmdletBinding()]
param(
    [string]$Config
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (-not $Config) { $Config = Join-Path $root 'tunnel.yml' }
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
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    throw "未找到 $Config，请按 README.md 创建 tunnel.yml。"
}
& $cfPath tunnel --config $Config ingress validate
if ($LASTEXITCODE -ne 0) { throw "tunnel.yml 校验失败" }
& $cfPath tunnel --no-autoupdate --config $Config run

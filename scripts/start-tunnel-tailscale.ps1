#Requires -Version 5.1
<#
.SYNOPSIS
  使用 Tailscale Funnel 将本机 127.0.0.1:18731 暴露为固定公网 HTTPS 域名（免费、无须自己买域名）。
#>
[CmdletBinding()]
param(
    [int]$Port = 18731
)

$ErrorActionPreference = 'Stop'
if (-not (Get-Command tailscale -ErrorAction SilentlyContinue)) {
    Write-Host "未检测到 Tailscale，请先安装：winget install Tailscale.Tailscale" -ForegroundColor Yellow
    Write-Host "安装并登录后，重新运行本脚本。"
    exit 1
}

$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $statusJson = tailscale status --json 2>$null
    $statusRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($statusRc -ne 0 -or -not $statusJson) {
    throw "Tailscale 尚未登录或服务未启动，请先打开 Tailscale 客户端并登录。"
}
$status = $statusJson | ConvertFrom-Json
$dnsName = ([string]$status.Self.DNSName).TrimEnd('.')
if (-not $dnsName) {
    throw "未获取到 MagicDNS 域名，请在 Tailscale 管理后台启用 MagicDNS 与 HTTPS / Funnel。"
}

Write-Host "即将把 https://$dnsName/ 转发到 http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host "请确保 config.toml 中的 public_url = `"https://$dnsName`"" -ForegroundColor Yellow
tailscale funnel --bg $Port
if ($LASTEXITCODE -ne 0) {
    throw "tailscale funnel 启动失败（退出码 $LASTEXITCODE），请确认 Tailscale 管理后台已启用 HTTPS 与 Funnel。"
}
tailscale funnel status
Write-Host "`nGemini 填写的 MCP 地址：https://$dnsName/mcp" -ForegroundColor Green

#Requires -Version 5.1
<#
.SYNOPSIS
  在当前用户注册表 (HKCU) 注册或卸载 Chrome / Edge Native Messaging Host（无需管理员权限）。
#>
[CmdletBinding()]
param(
    [string]$ExtensionId,
    [string]$StateDir,
    [ValidateSet('Both','Edge','Chrome')][string]$Browser = 'Both',
    [switch]$Unregister
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$hostName = 'com.pc_remote_mcp.browser'
$chromeKey = "HKCU:\Software\Google\Chrome\NativeMessagingHosts\$hostName"
$edgeKey = "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\$hostName"
$regKeys = @()
if ($Browser -in @('Chrome', 'Both')) { $regKeys += $chromeKey }
if ($Browser -in @('Edge', 'Both'))   { $regKeys += $edgeKey }

$manifestPath = Join-Path $root "$hostName.json"
$stateDirMarker = Join-Path $root 'state-dir.txt'
$launcher = Join-Path $PSScriptRoot 'native-host.cmd'

if ($Unregister) {
    foreach ($regKey in $regKeys) {
        if (Test-Path -LiteralPath $regKey) {
            Remove-Item -LiteralPath $regKey -Force
            Write-Host "已移除注册表项: $regKey"
        }
    }
    $anyRemaining = (Test-Path -LiteralPath $chromeKey) -or (Test-Path -LiteralPath $edgeKey)
    if (($Browser -eq 'Both' -or -not $anyRemaining) -and (Test-Path -LiteralPath $manifestPath)) {
        Remove-Item -LiteralPath $manifestPath -Force
        Write-Host "已删除清单: $manifestPath"
    }
    if (($Browser -eq 'Both' -or -not $anyRemaining) -and (Test-Path -LiteralPath $stateDirMarker)) {
        Remove-Item -LiteralPath $stateDirMarker -Force
        Write-Host "已删除状态目录标记: $stateDirMarker"
    }
    return
}

if (-not $ExtensionId -or $ExtensionId -notmatch '^[a-p]{32}$') {
    throw "请提供从 edge://extensions 或 chrome://extensions 复制的 32 位小写扩展 ID，例如：.\scripts\register-chrome.ps1 -ExtensionId abcdef... -Browser Edge"
}
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "未找到启动器: $launcher"
}

if ($StateDir) {
    New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
    $resolvedState = (Resolve-Path -LiteralPath $StateDir).Path
    [IO.File]::WriteAllText($stateDirMarker, $resolvedState, [Text.UTF8Encoding]::new($false))
} elseif (Test-Path -LiteralPath $stateDirMarker -PathType Leaf) {
    Remove-Item -LiteralPath $stateDirMarker -Force
}

$manifest = [ordered]@{
    name = $hostName
    description = 'pc-remote-mcp background Chrome/Edge tab bridge (pure Python)'
    path = $launcher
    type = 'stdio'
    allowed_origins = @("chrome-extension://$ExtensionId/")
}
[IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 4), [Text.UTF8Encoding]::new($false))
foreach ($regKey in $regKeys) {
    New-Item -Path $regKey -Force | Out-Null
    Set-Item -LiteralPath $regKey -Value $manifestPath
    Write-Host "已注册: $regKey" -ForegroundColor Green
}

Write-Host "后台浏览器桥接注册成功！" -ForegroundColor Green
Write-Host "Manifest: $manifestPath"
Write-Host "允许的扩展 ID: $ExtensionId"
Write-Host "提示：请回到目标 HTTPS 网站，点击右上角扩展图标 -> 「允许当前网站并连接」。"

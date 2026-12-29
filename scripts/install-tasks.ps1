#Requires -Version 5.1
<#
.SYNOPSIS
  为当前用户注册/卸载登录后静默自启的 Windows 计划任务（Limited 普通权限，无黑框窗口）：
  1. PC Remote MCP Gateway（本地网关 127.0.0.1:18731）
  2. PC Remote MCP Tunnel（若存在 state\cf-tunnel-token.txt 和 bin\cloudflared.exe，同时保活固定隧道）
#>
[CmdletBinding()]
param(
    [string]$Config,
    [switch]$Unregister
)

$ErrorActionPreference = 'Stop'
$gatewayTask = 'PC Remote MCP Gateway'
$tunnelTask = 'PC Remote MCP Tunnel'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (-not $Config) { $Config = Join-Path $root 'config.toml' }

if ($Unregister) {
    foreach ($name in @($gatewayTask, $tunnelTask)) {
        $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($task) {
            try {
                if ($task.State -eq 'Running') {
                    Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
                }
            } catch {}
            $task | Unregister-ScheduledTask -Confirm:$false
            Write-Host "已卸载计划任务: $name" -ForegroundColor Green
        } else {
            Write-Host "未找到计划任务（已卸载或未注册）: $name" -ForegroundColor Yellow
        }
    }
    return
}

$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pyw -PathType Leaf)) {
    throw "未找到 pythonw.exe，请先在 $root 运行 uv sync --extra dev"
}
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    throw "未找到配置文件: $Config"
}
$Config = (Resolve-Path -LiteralPath $Config).Path

$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$triggers = @(
    New-ScheduledTaskTrigger -AtLogOn -User $user
    New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
)

$gwAction = New-ScheduledTaskAction -Execute $pyw -Argument "-m pc_remote._gateway_runner --config `"$Config`"" -WorkingDirectory $root
Register-ScheduledTask -TaskName $gatewayTask -Action $gwAction -Principal $principal -Trigger $triggers -Settings $settings -Description 'pc-remote-mcp 网关登录后静默自启（普通用户权限，日志见 state\gateway.log）' -Force | Out-Null
Start-ScheduledTask -TaskName $gatewayTask
Write-Host "已注册并启动: $gatewayTask（无黑框，每分钟检测保活，日志见 state\gateway.log）" -ForegroundColor Green

$tokenFile = Join-Path $root 'state\cf-tunnel-token.txt'
$localCf = Join-Path $root 'bin\cloudflared.exe'
$cfExe = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
    $localCf
} else {
    $foundCf = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($foundCf) { $foundCf.Source } else { $null }
}
if ((Test-Path -LiteralPath $tokenFile -PathType Leaf) -and $cfExe) {
    $tnAction = New-ScheduledTaskAction -Execute $pyw -Argument "-m pc_remote._tunnel_runner" -WorkingDirectory $root
    Register-ScheduledTask -TaskName $tunnelTask -Action $tnAction -Principal $principal -Trigger $triggers -Settings $settings -Description 'pc-remote-mcp Cloudflare 固定隧道静默自启（普通用户权限）' -Force | Out-Null
    Start-ScheduledTask -TaskName $tunnelTask
    Write-Host "已注册并启动: $tunnelTask（无黑框，自动继承系统代理，每分钟检测保活，日志见 state\tunnel.log）" -ForegroundColor Green
} else {
    Write-Host "未检测到 state\cf-tunnel-token.txt 或 cloudflared.exe（bin\cloudflared.exe / PATH），仅注册了网关任务。" -ForegroundColor Yellow
}

Get-ScheduledTask -TaskName @($gatewayTask, $tunnelTask) -ErrorAction SilentlyContinue | Select-Object TaskName, State

#Requires -Version 5.1
<#
.SYNOPSIS
  一键 Quick Tunnel 联调脚本：自动启动 cloudflared -> 提取公网 HTTPS 域名 -> 生成一次性配对码 -> 启动网关。
  按 Ctrl+C 会自动停止后台 cloudflared 隧道。
#>
[CmdletBinding()]
param(
    [string]$Config,
    [ValidateSet('read','write','project','full')][string]$Access = 'read',
    [int]$Port = 18731,
    [ValidateSet('auto','http2','quic')][string]$Protocol = 'http2',
    [switch]$NoProxy
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$defaultConfig = Join-Path $root 'config.toml'
if (-not $Config) {
    $Config = $defaultConfig
} else {
    $Config = if ([IO.Path]::IsPathRooted($Config)) { [IO.Path]::GetFullPath($Config) } else { [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Config)) }
}
$exe = Join-Path $root '.venv\Scripts\pc-remote.exe'
$localCf = Join-Path $root 'bin\cloudflared.exe'
$cfPath = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
    $localCf
} else {
    $found = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($found) { $found.Source } else { $null }
}

if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "未找到 $exe，请先运行 uv sync --extra dev" }
if (-not $cfPath) { throw "未找到 cloudflared.exe" }
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    if ([IO.Path]::GetFullPath($Config) -ieq [IO.Path]::GetFullPath($defaultConfig)) {
        & $exe init --dir $root
        if ($LASTEXITCODE -ne 0) { throw "pc-remote init 失败 (exit=$LASTEXITCODE)" }
    } else {
        throw "未找到指定的配置文件: $Config"
    }
}

function Resolve-WindowsSystemProxy {
    $inet = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
    if (-not $inet -or $inet.ProxyEnable -ne 1 -or -not $inet.ProxyServer) { return $null }
    $rawProxy = ([string]$inet.ProxyServer).Trim()
    if (-not $rawProxy) { return $null }
    $chosen = $null
    if ($rawProxy -match '=|;') {
        $map = @{}
        foreach ($part in ($rawProxy -split ';')) {
            $item = $part.Trim()
            if ($item -match '^([a-zA-Z0-9]+)=(.+)$') {
                $map[$Matches[1].ToLowerInvariant()] = $Matches[2].Trim()
            }
        }
        if ($map.ContainsKey('https')) {
            $chosen = $map['https']
        } elseif ($map.ContainsKey('http')) {
            $chosen = $map['http']
        } elseif ($map.ContainsKey('socks')) {
            $chosen = $map['socks']
            if ($chosen -notmatch '://') { $chosen = "socks5://$chosen" }
        }
    } else {
        $chosen = $rawProxy
    }
    if (-not $chosen) { return $null }
    if ($chosen -notmatch '://') { $chosen = "http://$chosen" }
    return $chosen
}

$logDir = Join-Path $root 'state'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$cfLog = Join-Path $logDir 'quick-tunnel.log'
if (Test-Path -LiteralPath $cfLog) { Remove-Item -LiteralPath $cfLog -Force }

$cfArgs = @('tunnel', '--no-autoupdate', '--url', "http://127.0.0.1:$Port")
if ($Protocol -ne 'auto') { $cfArgs += @('--protocol', $Protocol) }

$savedProxyEnv = @{
    HTTPS_PROXY = $env:HTTPS_PROXY
    HTTP_PROXY  = $env:HTTP_PROXY
    ALL_PROXY   = $env:ALL_PROXY
    NO_PROXY    = $env:NO_PROXY
}
$cfProc = $null

try {
    # 若未指定 -NoProxy 且当前终端未显式设置 HTTPS_PROXY，自动继承 Windows 系统代理（如 v2rayN），并豁免本机回环地址
    if ($NoProxy) {
        Remove-Item Env:HTTPS_PROXY, Env:HTTP_PROXY, Env:ALL_PROXY -ErrorAction SilentlyContinue
        Write-Host "已按 -NoProxy 模式直连 Cloudflare（不经代理节点，避免共享出口 IP 触发 429 限流）" -ForegroundColor DarkGray
    } elseif (-not $env:HTTPS_PROXY) {
        $psrv = Resolve-WindowsSystemProxy
        if ($psrv) {
            $env:HTTPS_PROXY = $psrv
            $env:HTTP_PROXY = $psrv
            $env:NO_PROXY = '127.0.0.1,localhost,::1'
            Write-Host "已自动继承 Windows 系统代理 ($psrv)，并豁免 127.0.0.1/localhost" -ForegroundColor DarkGray
        }
    }

    Write-Host "1/3 正在建立 Cloudflare Quick Tunnel (protocol=$Protocol)..." -ForegroundColor Cyan
    $cfProc = Start-Process -FilePath $cfPath -ArgumentList $cfArgs -NoNewWindow -PassThru -RedirectStandardError $cfLog -RedirectStandardOutput (Join-Path $logDir 'quick-tunnel.out.log')

    $publicUrl = $null
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        if ($cfProc.HasExited) {
            $errText = if (Test-Path -LiteralPath $cfLog) { Get-Content -LiteralPath $cfLog -Raw } else { '' }
            throw "cloudflared 意外退出 (code=$($cfProc.ExitCode)):`n$errText"
        }
        if (Test-Path -LiteralPath $cfLog) {
            $txt = Get-Content -LiteralPath $cfLog -Raw -ErrorAction SilentlyContinue
            if ($txt -match 'https://[a-zA-Z0-9-]+\.trycloudflare\.com') {
                $publicUrl = $Matches[0]
                break
            }
        }
    }
    if (-not $publicUrl) {
        $errText = if (Test-Path -LiteralPath $cfLog) { Get-Content -LiteralPath $cfLog -Raw } else { '' }
        throw "等待 Quick Tunnel 域名超时，日志如下：`n$errText"
    }

    Write-Host "`n2/3 已拿到临时公网 HTTPS 地址！" -ForegroundColor Green
    Write-Host "==========================================================" -ForegroundColor DarkCyan
    Write-Host "在 https://gemini.google.com/apps -> Custom apps 填入：" -ForegroundColor White
    Write-Host "  MCP URL : $publicUrl/mcp" -ForegroundColor Yellow
    Write-Host "  当前权限 : $Access" -ForegroundColor White
    Write-Host "==========================================================" -ForegroundColor DarkCyan

    & $exe pair --config $Config --public-url $publicUrl --listen-port $Port --access $Access
    if ($LASTEXITCODE -ne 0) { throw "pc-remote pair 失败 (exit=$LASTEXITCODE)" }

    Write-Host "`n3/3 正在启动本机 MCP 网关（按 Ctrl+C 停止网关并关闭隧道）..." -ForegroundColor Cyan
    & $exe serve --config $Config --public-url $publicUrl --listen-port $Port --access $Access
}
finally {
    if ($cfProc -and -not $cfProc.HasExited) {
        Write-Host "`n正在关闭 Cloudflare Quick Tunnel..." -ForegroundColor Yellow
        Stop-Process -Id $cfProc.Id -Force -ErrorAction SilentlyContinue
    }
    foreach ($k in $savedProxyEnv.Keys) {
        $v = $savedProxyEnv[$k]
        if ($null -eq $v) {
            Remove-Item -LiteralPath "Env:$k" -ErrorAction SilentlyContinue
        } else {
            Set-Item -LiteralPath "Env:$k" -Value $v
        }
    }
}

#Requires -Version 5.1
<#
.SYNOPSIS
  前台启动本地 pc-remote-mcp 网关（强制监听 127.0.0.1）。
#>
[CmdletBinding()]
param(
    [string]$Config,
    [string]$PublicUrl,
    [ValidateSet('read','write','project','full')][string]$Access,
    [int]$Port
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
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw "未找到 .venv，请先在 $root 运行: uv sync --extra dev"
}
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) {
    if ([IO.Path]::GetFullPath($Config) -ieq [IO.Path]::GetFullPath($defaultConfig)) {
        & $exe init --dir $root
        if ($LASTEXITCODE -ne 0) {
            throw "pc-remote init 失败 (exit=$LASTEXITCODE)"
        }
    } else {
        throw "未找到指定的配置文件: $Config"
    }
}

$argsList = @('serve', '--config', $Config)
if ($PublicUrl) { $argsList += @('--public-url', $PublicUrl) }
if ($Access) { $argsList += @('--access', $Access) }
if ($Port) { $argsList += @('--listen-port', "$Port") }

& $exe @argsList

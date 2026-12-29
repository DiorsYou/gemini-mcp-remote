#Requires -Version 5.1
<#
.SYNOPSIS
  为当前用户注册或卸载全局 `pc-remote` 命令（不污染系统 Python/venv）。
  在 <项目根目录>\bin\pc-remote.cmd 生成薄包装脚本，并将 <项目根目录>\bin 加入当前用户 PATH。
.EXAMPLE
  .\scripts\install-cli.ps1
  .\scripts\install-cli.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [Alias('Unregister')]
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$binDir = Join-Path $root 'bin'
$shimPath = Join-Path $binDir 'pc-remote.cmd'
$exePath = Join-Path $root '.venv\Scripts\pc-remote.exe'

function Normalize-PathEntry {
    param([string]$Entry)
    if ($null -eq $Entry) { return '' }
    $trimmed = $Entry.Trim()
    if ($trimmed.Length -gt 3) {
        $trimmed = $trimmed.TrimEnd('\', '/')
    }
    return $trimmed
}

function Broadcast-EnvironmentChange {
    try {
        if (-not ('PcRemoteNative.EnvBroadcast' -as [type])) {
            Add-Type -Namespace 'PcRemoteNative' -Name 'EnvBroadcast' -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true, CharSet = System.Runtime.InteropServices.CharSet.Auto)]
public static extern System.IntPtr SendMessageTimeout(
    System.IntPtr hWnd,
    uint Msg,
    System.UIntPtr wParam,
    string lParam,
    uint fuFlags,
    uint uTimeout,
    out System.UIntPtr lpdwResult
);
'@
        }
        $result = [System.UIntPtr]::Zero
        [void][PcRemoteNative.EnvBroadcast]::SendMessageTimeout(
            [System.IntPtr]0xFFFF,
            0x001A,
            [System.UIntPtr]::Zero,
            'Environment',
            0x0002,
            1000,
            [ref]$result
        )
    } catch {
        # 某些安全软件可能拦截动态 Add-Type 编译；注册表 PATH 已写入，新开终端仍正常生效
    }
}

function Update-UserPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$TargetDir,
        [switch]$Remove
    )

    $normalizedTarget = Normalize-PathEntry $TargetDir
    $regKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
    if ($null -eq $regKey) {
        throw '无法打开注册表 HKCU:\Environment 进行写入。'
    }

    try {
        $rawPath = $regKey.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $valueKind = [Microsoft.Win32.RegistryValueKind]::ExpandString
        if ($null -ne $rawPath) {
            try {
                $valueKind = $regKey.GetValueKind('Path')
            } catch {
                $valueKind = [Microsoft.Win32.RegistryValueKind]::ExpandString
            }
        } else {
            $rawPath = ''
        }

        $entries = New-Object System.Collections.Generic.List[string]
        $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
        $existed = $false

        foreach ($part in ($rawPath -split ';')) {
            $clean = Normalize-PathEntry $part
            if (-not $clean) { continue }
            if ($clean -ieq $normalizedTarget) {
                $existed = $true
                if ($Remove) { continue }
            }
            if ($seen.Add($clean)) {
                [void]$entries.Add($part.Trim())
            }
        }

        $changed = $false
        if ($Remove) {
            $changed = $existed
        } elseif (-not $existed) {
            [void]$entries.Add($TargetDir)
            $changed = $true
        }

        if ($changed) {
            $newUserPath = ($entries.ToArray()) -join ';'
            $regKey.SetValue('Path', $newUserPath, $valueKind)
            Broadcast-EnvironmentChange
        }
    } finally {
        $regKey.Dispose()
    }

    # 同步刷新当前 PowerShell 会话的 $env:Path，免重启当前终端即可使用
    $sessionParts = @()
    $sessionSeen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($part in ($env:Path -split ';')) {
        $clean = Normalize-PathEntry $part
        if (-not $clean) { continue }
        if ($Remove -and ($clean -ieq $normalizedTarget)) { continue }
        if ($sessionSeen.Add($clean)) {
            $sessionParts += $part.Trim()
        }
    }
    if (-not $Remove -and $sessionSeen.Add($normalizedTarget)) {
        $sessionParts += $TargetDir
    }
    $env:Path = $sessionParts -join ';'

    return $changed
}

if ($Uninstall) {
    if (Test-Path -LiteralPath $shimPath -PathType Leaf) {
        Remove-Item -LiteralPath $shimPath -Force
        Write-Host "已删除全局命令包装脚本: $shimPath" -ForegroundColor Green
    } else {
        Write-Host "未找到包装脚本（可能已卸载）: $shimPath" -ForegroundColor Yellow
    }

    $removedFromPath = Update-UserPath -TargetDir $binDir -Remove
    if ($removedFromPath) {
        Write-Host "已从当前用户 PATH 移除: $binDir" -ForegroundColor Green
    } else {
        Write-Host "当前用户 PATH 中未包含: $binDir" -ForegroundColor Yellow
    }
    Write-Host '新开终端后全局 pc-remote 命令将不再可用。' -ForegroundColor Cyan
    return
}

if (-not (Test-Path -LiteralPath $exePath -PathType Leaf)) {
    throw "未找到 $exePath，请先在 $root 运行: uv sync --extra dev"
}

if (-not (Test-Path -LiteralPath $binDir -PathType Container)) {
    New-Item -ItemType Directory -Path $binDir -Force | Out-Null
}

# 纯 ASCII 包装脚本，避免中文 Windows 下 cmd.exe 的 GBK/UTF-8 乱码，也不把 .venv\Scripts 暴露到全局 PATH
$shimContent = @(
    '@echo off'
    'setlocal'
    'set "PYTHONUTF8=1"'
    'set "PC_REMOTE_EXE=%~dp0..\.venv\Scripts\pc-remote.exe"'
    'if not exist "%PC_REMOTE_EXE%" ('
    '  echo [pc-remote] Executable not found: "%PC_REMOTE_EXE%" 1>&2'
    '  echo [pc-remote] Run "uv sync --extra dev" in the repository root first. 1>&2'
    '  exit /b 1'
    ')'
    '"%PC_REMOTE_EXE%" %*'
    'exit /b %ERRORLEVEL%'
) -join "`r`n"

$asciiEncoding = New-Object System.Text.ASCIIEncoding
[System.IO.File]::WriteAllText($shimPath, ($shimContent + "`r`n"), $asciiEncoding)
Write-Host "已生成全局命令包装脚本: $shimPath" -ForegroundColor Green

$addedToPath = Update-UserPath -TargetDir $binDir
if ($addedToPath) {
    Write-Host "已将目录加入当前用户 PATH: $binDir" -ForegroundColor Green
} else {
    Write-Host "当前用户 PATH 已包含: $binDir" -ForegroundColor Cyan
}

$cfgFile = Join-Path $root 'config.toml'
if (-not (Test-Path -LiteralPath $cfgFile -PathType Leaf)) {
    Write-Host "提示：尚未检测到 $cfgFile，请运行 pc-remote init --dir `"$root`" 初始化配置。" -ForegroundColor Yellow
}

Write-Host ''
Write-Host '注册完成！以后在任意目录（新开终端或当前终端）都可以直接运行：' -ForegroundColor Green
Write-Host '  pc-remote pair     # 生成 10 分钟一次性配对码（自动读取项目 config.toml）'
Write-Host '  pc-remote doctor   # 本机环境与工作区体检'
Write-Host '  pc-remote revoke   # 撤销全部 OAuth 授权令牌'
Write-Host '如需卸载：.\scripts\install-cli.ps1 -Uninstall' -ForegroundColor DarkGray

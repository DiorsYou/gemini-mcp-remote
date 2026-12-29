#Requires -Version 5.1
<#
.SYNOPSIS
  零依赖安装或卸载 pc-remote-mcp 的本地 VS Code 伴生扩展（同步当前文件、光标、选中代码与报错，零网络/零 API）。
  无需 Node/npm/vsce：使用 .NET ZipArchive 打包标准 .vsix 并通过 `code --install-extension` 注册；
  若本机未找到 `code` CLI，则自动回退到 `%USERPROFILE%\.vscode\extensions\` 目录安装。
.EXAMPLE
  .\scripts\install-vscode.ps1
  .\scripts\install-vscode.ps1 -StateDir C:\path\to\gemini-mcp-remote\state
  .\scripts\install-vscode.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$StateDir,
    [string]$ExtensionsDir,
    [Alias('Unregister')]
    [switch]$Uninstall,
    [switch]$NoCodeCli
)

$ErrorActionPreference = 'Stop'

$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$extSrc = Join-Path $root 'vscode-extension'
$pkgPath = Join-Path $extSrc 'package.json'
if (-not (Test-Path -LiteralPath $pkgPath -PathType Leaf)) {
    throw "未找到 VS Code 扩展源码: $pkgPath"
}

$pkg = Get-Content -LiteralPath $pkgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$publisher = [string]$pkg.publisher
$name = [string]$pkg.name
$version = [string]$pkg.version
$extId = "$publisher.$name"
$folderName = "$extId-$version"

$hasExplicitExtensionsDir = $PSBoundParameters.ContainsKey('ExtensionsDir') -and -not [string]::IsNullOrWhiteSpace($ExtensionsDir)
if (-not $ExtensionsDir) {
    $ExtensionsDir = Join-Path $env:USERPROFILE '.vscode\extensions'
}
$targetDir = Join-Path $ExtensionsDir $folderName

function Find-CodeCli {
    $cmd = Get-Command code -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Microsoft VS Code\bin\code.cmd",
        "$env:ProgramFiles\Microsoft VS Code\bin\code.cmd",
        "${env:ProgramFiles(x86)}\Microsoft VS Code\bin\code.cmd"
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c -PathType Leaf) { return $c }
    }
    return $null
}

$codeCli = if ($NoCodeCli) { $null } else { Find-CodeCli }

if ($Uninstall) {
    if ($codeCli) {
        Write-Host "正在通过 VS Code CLI 卸载扩展: $extId ..." -ForegroundColor Cyan
        $uninstallArgs = @('--uninstall-extension', $extId)
        if ($hasExplicitExtensionsDir) {
            $uninstallArgs += @('--extensions-dir', $ExtensionsDir)
        }
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $codeCli @uninstallArgs 2>&1 | Out-Host
        } finally {
            $ErrorActionPreference = $prevEap
        }
    }
    if (Test-Path -LiteralPath $targetDir) {
        Remove-Item -LiteralPath $targetDir -Recurse -Force
        Write-Host "已删除扩展目录: $targetDir" -ForegroundColor Green
    }
    Write-Host '卸载完成，请重新加载 VS Code 窗口（Ctrl+Shift+P -> Reload Window）。' -ForegroundColor Cyan
    return
}

if (-not $StateDir) {
    $StateDir = Join-Path $root 'state'
}
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
$resolvedState = (Resolve-Path -LiteralPath $StateDir).Path

if ($codeCli) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem

    $vsixPath = Join-Path ([IO.Path]::GetTempPath()) ("$folderName-" + [Guid]::NewGuid().ToString('N').Substring(0, 8) + '.vsix')
    $contentTypes = @'
<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".txt" ContentType="text/plain"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
'@
    $xmlName = [System.Security.SecurityElement]::Escape($name)
    $xmlVersion = [System.Security.SecurityElement]::Escape($version)
    $xmlPublisher = [System.Security.SecurityElement]::Escape($publisher)
    $xmlDisplayName = [System.Security.SecurityElement]::Escape([string]$pkg.displayName)
    $xmlDescription = [System.Security.SecurityElement]::Escape([string]$pkg.description)
    $vsixManifest = @"
<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Language="en-US" Id="$xmlName" Version="$xmlVersion" Publisher="$xmlPublisher"/>
    <DisplayName>$xmlDisplayName</DisplayName>
    <Description xml:space="preserve">$xmlDescription</Description>
    <Categories>Other</Categories>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>
  </Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
  </Assets>
</PackageManifest>
"@

    $utf8NoBom = [Text.UTF8Encoding]::new($false)
    function Add-ZipTextEntry($zip, [string]$entryName, [string]$text) {
        $entry = $zip.CreateEntry($entryName)
        $stream = $entry.Open()
        try {
            $bytes = $utf8NoBom.GetBytes($text)
            $stream.Write($bytes, 0, $bytes.Length)
        } finally {
            $stream.Dispose()
        }
    }

    try {
        $fs = [IO.File]::Open($vsixPath, [IO.FileMode]::Create)
        try {
            $zip = New-Object System.IO.Compression.ZipArchive($fs, [System.IO.Compression.ZipArchiveMode]::Create)
            try {
                Add-ZipTextEntry $zip '[Content_Types].xml' $contentTypes
                Add-ZipTextEntry $zip 'extension.vsixmanifest' $vsixManifest
                Add-ZipTextEntry $zip 'extension/package.json' (Get-Content -LiteralPath $pkgPath -Raw -Encoding UTF8)
                Add-ZipTextEntry $zip 'extension/extension.js' (Get-Content -LiteralPath (Join-Path $extSrc 'extension.js') -Raw -Encoding UTF8)
                Add-ZipTextEntry $zip 'extension/state-dir.txt' $resolvedState
            } finally {
                $zip.Dispose()
            }
        } finally {
            $fs.Dispose()
        }

        Write-Host "正在安装本地 VS Code 扩展 ($extId v$version)..." -ForegroundColor Cyan
        $installArgs = @('--install-extension', $vsixPath, '--force')
        if ($hasExplicitExtensionsDir) {
            $installArgs += @('--extensions-dir', $ExtensionsDir)
        }
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $codeCli @installArgs 2>&1 | Out-Host
            $rc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($rc -ne 0) {
            throw "VS Code CLI 安装返回非零退出码: $rc"
        }
    } finally {
        if (Test-Path -LiteralPath $vsixPath) {
            Remove-Item -LiteralPath $vsixPath -Force -ErrorAction SilentlyContinue
        }
    }
} else {
    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    Copy-Item -LiteralPath $pkgPath -Destination (Join-Path $targetDir 'package.json') -Force
    Copy-Item -LiteralPath (Join-Path $extSrc 'extension.js') -Destination (Join-Path $targetDir 'extension.js') -Force
    [IO.File]::WriteAllText((Join-Path $targetDir 'state-dir.txt'), $resolvedState, [Text.UTF8Encoding]::new($false))
    Write-Host "未找到 code CLI，已直接复制到扩展目录: $targetDir" -ForegroundColor Yellow
}

Write-Host ''
Write-Host 'VS Code 伴生扩展安装完成！' -ForegroundColor Green
Write-Host "上下文同步目标: $(Join-Path $resolvedState 'vscode_context.json')"
Write-Host '使用方法：'
Write-Host '  1. 重启 VS Code（或按 Ctrl+Shift+P 运行 Developer: Reload Window）'
Write-Host '  2. 右下角出现 "MCP Sync" 状态栏图标即表示已生效（点击可随时暂停/恢复）'
Write-Host '  3. 在代码中框选任意片段，按 Ctrl+Alt+G 自动复制提示词，到右侧 Gemini 窗口粘贴即可'
Write-Host '如需卸载：.\scripts\install-vscode.ps1 -Uninstall' -ForegroundColor DarkGray

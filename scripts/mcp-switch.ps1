#Requires -Version 5.1
<#
.SYNOPSIS
  PC Remote MCP 桌面图形开关（零依赖 WinForms，全异步不阻塞 UI，无需计划任务权限，支持窗口缩放与完整日志）。
  默认采用纯用户态进程直接启停网关与隧道，避免触发安全软件对脚本注册计划任务的拦截。
.PARAMETER Config
  指定 config.toml 路径，默认使用仓库根目录下的 config.toml。
.PARAMETER CreateShortcut
  在当前用户桌面创建无黑框快捷方式后退出。
.PARAMETER ShortcutName
  桌面快捷方式名称（不含 .lnk），默认 "PC Remote MCP 开关"。
.PARAMETER CreateWorkspaceShortcut
  在当前用户桌面创建“一键并排工作台”无黑框快捷方式后退出（双击直接按已保存的布局/比例自动拉起并贴边排好 VS Code、浏览器与 Gemini 侧窗）。
.PARAMETER WorkspaceShortcutName
  工作台桌面快捷方式名称（不含 .lnk），默认 "PC Remote 工作台"。
#>
[CmdletBinding()]
param(
    [string]$Config,
    [switch]$CreateShortcut,
    [string]$ShortcutName = 'PC Remote MCP 开关',
    [switch]$CreateWorkspaceShortcut,
    [string]$WorkspaceShortcutName = 'PC Remote 工作台'
)

$Root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$ConfigPath = if ($Config) {
    if ([IO.Path]::IsPathRooted($Config)) { [IO.Path]::GetFullPath($Config) }
    else { [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Config)) }
} else {
    Join-Path $Root 'config.toml'
}
$SelftestScript = Join-Path $Root 'scripts\selftest.ps1'
$PcRemoteExe = Join-Path $Root '.venv\Scripts\pc-remote.exe'
$PywExe = Join-Path $Root '.venv\Scripts\pythonw.exe'
$GatewayTask = 'PC Remote MCP Gateway'
$TunnelTask = 'PC Remote MCP Tunnel'

function Resolve-BasePython([bool]$Windowless = $true) {
    $exeName = if ($Windowless) { 'pythonw.exe' } else { 'python.exe' }
    $venvPy = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPy -PathType Leaf) {
        try {
            $cand = (& $venvPy -c "import sys, pathlib; p = pathlib.Path(sys.base_prefix) / '$exeName'; print(p if p.is_file() else '')" 2>$null | Out-String).Trim()
            if ($cand -and (Test-Path -LiteralPath $cand -PathType Leaf)) {
                return $cand
            }
        } catch {}
    }
    $sysPy = Get-Command $exeName -ErrorAction SilentlyContinue
    if ($sysPy -and $sysPy.Source -and ($sysPy.Source -notlike "$Root\.venv\*")) {
        return $sysPy.Source
    }
    return $null
}

function New-WorkspaceDesktopShortcut([string]$Name = 'PC Remote 工作台') {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $shortcutPath = Join-Path $desktop "$Name.lnk"
    $realPyw = Resolve-BasePython $true
    $srcDir = Join-Path $Root 'src'
    $prefsFile = Join-Path $Root 'state\mcp-switch-prefs.json'

    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($shortcutPath)
    if ($realPyw) {
        $srcEsc = $srcDir.Replace('\', '\\').Replace("'", "\'")
        $prefsEsc = $prefsFile.Replace('\', '\\').Replace("'", "\'")
        $pyCode = "import sys; sys.path.insert(0, '$srcEsc'); from pc_remote._desktop_tile import main; raise SystemExit(main(['--prefs', '$prefsEsc']))"
        $sc.TargetPath = $realPyw
        $sc.Arguments = "-c `"$pyCode`""
    } else {
        $fallbackPy = Join-Path $Root '.venv\Scripts\pythonw.exe'
        $sc.TargetPath = $fallbackPy
        $sc.Arguments = "-m pc_remote._desktop_tile --prefs `"$prefsFile`""
    }
    $sc.WorkingDirectory = $Root
    $sc.Description = '一键并排工作台：自动拉起并贴边排好 VS Code、浏览器与 Gemini 侧窗（可随时自由调整大小）'
    $sc.IconLocation = "$env:SystemRoot\System32\imageres.dll,110"
    $sc.Save()
    return [pscustomobject]@{
        Path = $shortcutPath
        Host = if ($realPyw) { $realPyw } else { $sc.TargetPath }
    }
}

if ($CreateShortcut -or $CreateWorkspaceShortcut) {
    if ($CreateShortcut) {
        $desktop = [Environment]::GetFolderPath('Desktop')
        $shortcutPath = Join-Path $desktop "$ShortcutName.lnk"
        $selfScript = $MyInvocation.MyCommand.Path

        # 解析底层原生 pythonw.exe（绕开 .venv\Scripts\pythonw.exe 垫片的 Job Object，否则子进程拉起 Chrome/Edge 会触发 0x80000003 沙箱崩溃）
        $realPyw = Resolve-BasePython $true

        # 清理旧版本可能遗留的 launch-mcp-switch.vbs
        $oldVbs = Join-Path $Root 'state\launch-mcp-switch.vbs'
        if (Test-Path -LiteralPath $oldVbs) {
            Remove-Item -LiteralPath $oldVbs -Force -ErrorAction SilentlyContinue
        }

        $ws = New-Object -ComObject WScript.Shell
        $sc = $ws.CreateShortcut($shortcutPath)
        if ($realPyw) {
            $psArgs = @('powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $selfScript)
            if ($Config) { $psArgs += @('-Config', $ConfigPath) }
            $pyList = ($psArgs | ForEach-Object { "'" + $_.Replace('\', '\\').Replace("'", "\'") + "'" }) -join ','
            $pyCode = "import subprocess; subprocess.Popen([$pyList], creationflags=0x08000000, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)"
            $sc.TargetPath = $realPyw
            $sc.Arguments = "-c `"$pyCode`""
        } else {
            $argList = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$selfScript`""
            if ($Config) { $argList += " -Config `"$ConfigPath`"" }
            $sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
            $sc.Arguments = $argList
        }
        $sc.WorkingDirectory = $Root
        $sc.Description = 'PC Remote MCP 图形开关：一键启停网关与 Cloudflare 隧道'
        $sc.IconLocation = "$env:SystemRoot\System32\imageres.dll,109"
        $sc.Save()
        Write-Host "已创建桌面快捷方式: $shortcutPath" -ForegroundColor Green
        if ($realPyw) {
            Write-Host "静默宿主: $realPyw" -ForegroundColor DarkGray
        }
    }

    if ($CreateWorkspaceShortcut) {
        $wsRes = New-WorkspaceDesktopShortcut -Name $WorkspaceShortcutName
        Write-Host "已创建工作台桌面快捷方式: $($wsRes.Path)" -ForegroundColor Green
        Write-Host "静默宿主: $($wsRes.Host)" -ForegroundColor DarkGray
    }
    return
}

# Zero-compile window activation via WScript.Shell COM (never invokes csc.exe or writes to %TEMP%)
function Try-ActivateWindow([object]$Target) {
    if ($null -eq $Target) { return $false }
    try {
        $ws = New-Object -ComObject WScript.Shell
        return [bool]$ws.AppActivate($Target)
    } catch {
        return $false
    }
}

# Single-instance guard per config path: if already open, focus existing window and exit
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $cfgKeyBytes = [Text.Encoding]::UTF8.GetBytes($ConfigPath.ToLowerInvariant())
    $cfgHash = ([BitConverter]::ToString($sha.ComputeHash($cfgKeyBytes)) -replace '-', '').Substring(0, 16)
} finally {
    $sha.Dispose()
}
$mutexName = "Local\PcRemoteMcpSwitch_$cfgHash"
$createdNew = $false
$singleMutex = New-Object System.Threading.Mutex($true, $mutexName, [ref]$createdNew)
if (-not $createdNew) {
    try {
        $activated = $false
        $existing = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue | Where-Object {
            ($_.ProcessId -ne $PID) -and ($_.CommandLine -like '*mcp-switch.ps1*')
        }
        foreach ($p in $existing) {
            if (Try-ActivateWindow ([int]$p.ProcessId)) {
                $activated = $true
                break
            }
        }
        if (-not $activated) {
            [void](Try-ActivateWindow 'PC Remote MCP 开关')
        }
    } catch {}
    try { $singleMutex.Dispose() } catch {}
    return
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

function Get-ConfigSettings {
    $url = ''
    $port = 18731
    if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
        $text = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if ($text -match '(?m)^\s*public_url\s*=\s*["'']([^"'']+)["'']') {
            $url = $Matches[1].TrimEnd('/')
        }
        if ($text -match '(?m)^\s*listen_port\s*=\s*(\d+)') {
            $port = [int]$Matches[1]
        }
    }
    [pscustomobject]@{
        PublicUrl = $url
        Port      = $port
    }
}

$cfg = Get-ConfigSettings
$script:publicUrl = $cfg.PublicUrl
$script:listenPort = $cfg.Port
$script:focusTimers = New-Object System.Collections.Generic.List[object]

# Background Runspace helpers (never block the WinForms UI thread)
$script:statusTask = $null
$script:statusStartedAt = $null
$script:statusManual = $false
$script:actionTask = $null
$script:actionName = ''
$script:actionStartedAt = $null
$script:lastPollAt = [DateTime]::MinValue
$script:closing = $false

function Start-BgTask([scriptblock]$Script, [hashtable]$Params) {
    $ps = [powershell]::Create()
    [void]$ps.AddScript($Script)
    foreach ($k in $Params.Keys) {
        [void]$ps.AddParameter($k, $Params[$k])
    }
    $ar = $ps.BeginInvoke()
    return [pscustomobject]@{ PS = $ps; Async = $ar }
}

function Dispose-BgTask($task) {
    if ($null -eq $task) { return }
    if ($task.Async.IsCompleted) {
        try { $task.PS.Dispose() } catch {}
    } else {
        try { [void]$task.PS.BeginStop($null, $null) } catch {}
    }
}

$sbStatus = {
    param([string]$RootDir, [int]$LauncherPid, [int]$Port)
    $gwOpen = $false
    $tcp = $null
    $iar = $null
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect('127.0.0.1', $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(300, $false) -and $tcp.Connected) {
            $gwOpen = $true
        }
    } catch {
        $gwOpen = $false
    } finally {
        if ($iar -and $iar.AsyncWaitHandle) { try { $iar.AsyncWaitHandle.Close() } catch {} }
        if ($tcp) { try { $tcp.Close() } catch {} }
    }

    $localCf = Join-Path $RootDir 'bin\cloudflared.exe'
    $cfBin = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
        $localCf
    } else {
        $foundCf = Get-Command cloudflared -ErrorAction SilentlyContinue
        if ($foundCf) { $foundCf.Source } else { $null }
    }
    $filter = "Name='pythonw.exe' OR Name='python.exe' OR Name='cloudflared.exe' OR Name='pc-remote.exe'"
    $procs = @(Get-CimInstance Win32_Process -Filter $filter -ErrorAction SilentlyContinue | Where-Object {
        ($_.ProcessId -ne $LauncherPid) -and (
            ($cfBin -and $_.ExecutablePath -and ($_.ExecutablePath -ieq $cfBin)) -or
            ($_.CommandLine -like '*pc_remote._gateway_runner*') -or
            ($_.CommandLine -like '*pc_remote._tunnel_runner*') -or
            ($_.CommandLine -like '*pc_remote.cli*serve*') -or
            ($_.CommandLine -like '*pc-remote*serve*')
        )
    })

    $gwProcs = @($procs | Where-Object { $_.CommandLine -like '*pc_remote._gateway_runner*' -or $_.CommandLine -like '*serve*' })
    $tnProcs = @($procs | Where-Object { $_.CommandLine -like '*pc_remote._tunnel_runner*' })
    $cfProcs = @($procs | Where-Object { $_.Name -ieq 'cloudflared.exe' })

    # Deduplicate .venv\Scripts\pythonw.exe trampoline parent vs real pythonw.exe child PIDs
    $gwParents = @($gwProcs | Select-Object -ExpandProperty ParentProcessId)
    $gwLeaf = @($gwProcs | Where-Object { $_.ProcessId -notin $gwParents })
    if ($gwLeaf.Count -eq 0) { $gwLeaf = $gwProcs }

    $tnParents = @($tnProcs | Select-Object -ExpandProperty ParentProcessId)
    $tnLeaf = @($tnProcs | Where-Object { $_.ProcessId -notin $tnParents })
    if ($tnLeaf.Count -eq 0) { $tnLeaf = $tnProcs }

    $gwPids = @($gwLeaf | Select-Object -ExpandProperty ProcessId)
    $tnPids = @($tnLeaf | Select-Object -ExpandProperty ProcessId)
    $cfPids = @($cfProcs | Select-Object -ExpandProperty ProcessId)

    [pscustomobject]@{
        GatewayOk        = $gwOpen
        GatewayProc      = ($gwPids.Count -gt 0)
        GatewayPids      = $gwPids
        TunnelUp         = ($cfPids.Count -gt 0)
        TunnelRunner     = ($tnPids.Count -gt 0)
        TunnelRunnerPids = $tnPids
        CloudflaredPids  = $cfPids
        ProcCount        = ($gwPids.Count + $tnPids.Count + $cfPids.Count)
        CheckedAt        = (Get-Date -Format 'HH:mm:ss')
    }
}

$sbStart = {
    param([string]$RootDir, [string]$CfgPath, [string]$PywPath, [int]$Port, [int]$LauncherPid)
    $details = New-Object System.Collections.Generic.List[string]
    if (-not (Test-Path -LiteralPath $PywPath -PathType Leaf)) {
        return [pscustomobject]@{ Ok = $false; Msg = "未找到 pythonw.exe: $PywPath (请先在仓库目录运行 uv sync --extra dev)" }
    }
    if (-not (Test-Path -LiteralPath $CfgPath -PathType Leaf)) {
        return [pscustomobject]@{ Ok = $false; Msg = "未找到配置文件: $CfgPath (请先运行 pc-remote init)" }
    }

    $localCf = Join-Path $RootDir 'bin\cloudflared.exe'
    $cfBin = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
        $localCf
    } else {
        $foundCf = Get-Command cloudflared -ErrorAction SilentlyContinue
        if ($foundCf) { $foundCf.Source } else { $null }
    }
    $tokenFile = Join-Path $RootDir 'state\cf-tunnel-token.txt'
    $filter = "Name='pythonw.exe' OR Name='python.exe' OR Name='cloudflared.exe' OR Name='pc-remote.exe'"
    $existing = @(Get-CimInstance Win32_Process -Filter $filter -ErrorAction SilentlyContinue | Where-Object {
        ($_.ProcessId -ne $LauncherPid) -and (
            ($cfBin -and $_.ExecutablePath -and ($_.ExecutablePath -ieq $cfBin)) -or
            ($_.CommandLine -like '*pc_remote._gateway_runner*') -or
            ($_.CommandLine -like '*pc_remote._tunnel_runner*') -or
            ($_.CommandLine -like '*pc_remote.cli*serve*') -or
            ($_.CommandLine -like '*pc-remote*serve*')
        )
    })

    $gwExisting = @($existing | Where-Object { $_.CommandLine -like '*pc_remote._gateway_runner*' -or $_.CommandLine -like '*serve*' })
    $tnExisting = @($existing | Where-Object { $_.CommandLine -like '*pc_remote._tunnel_runner*' -or $_.Name -ieq 'cloudflared.exe' })

    # 1. Start Gateway directly as a detached user-mode pythonw process (no Task Scheduler / UAC / AV trigger)
    if ($gwExisting.Count -gt 0) {
        $gwIds = ($gwExisting | Select-Object -ExpandProperty ProcessId) -join ','
        $details.Add("网关进程已在运行 (PID=$gwIds)，跳过重复启动。")
    } else {
        $psiGw = New-Object System.Diagnostics.ProcessStartInfo
        $psiGw.FileName = $PywPath
        $psiGw.Arguments = "-m pc_remote._gateway_runner --config `"$CfgPath`""
        $psiGw.WorkingDirectory = $RootDir
        $psiGw.UseShellExecute = $false
        $psiGw.CreateNoWindow = $true
        $pGw = [System.Diagnostics.Process]::Start($psiGw)
        if ($pGw) {
            $details.Add("已启动网关进程 (PID=$($pGw.Id))。")
            $pGw.Dispose()
        }
    }

    # 2. Start Cloudflare Tunnel directly if binary and token exist
    $hasTunnel = [bool]$cfBin -and (Test-Path -LiteralPath $tokenFile -PathType Leaf)
    if ($hasTunnel) {
        if ($tnExisting.Count -gt 0) {
            $tnIds = ($tnExisting | Select-Object -ExpandProperty ProcessId) -join ','
            $details.Add("隧道进程已在运行 (PID=$tnIds)，跳过重复启动。")
        } else {
            $psiTn = New-Object System.Diagnostics.ProcessStartInfo
            $psiTn.FileName = $PywPath
            $psiTn.Arguments = '-m pc_remote._tunnel_runner'
            $psiTn.WorkingDirectory = $RootDir
            $psiTn.UseShellExecute = $false
            $psiTn.CreateNoWindow = $true
            $pTn = [System.Diagnostics.Process]::Start($psiTn)
            if ($pTn) {
                $details.Add("已启动隧道守护进程 (PID=$($pTn.Id))。")
                $pTn.Dispose()
            }
        }
    } else {
        $details.Add('未检测到 cloudflared.exe（bin\cloudflared.exe / PATH）或 state\cf-tunnel-token.txt，仅启动了本地网关。')
    }

    # 3. Wait up to 6s for local gateway port to come up
    $gwReady = $false
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Milliseconds 400
        $tcp = $null
        $iar = $null
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $iar = $tcp.BeginConnect('127.0.0.1', $Port, $null, $null)
            if ($iar.AsyncWaitHandle.WaitOne(250, $false) -and $tcp.Connected) {
                $gwReady = $true
            }
        } catch {} finally {
            if ($iar -and $iar.AsyncWaitHandle) { try { $iar.AsyncWaitHandle.Close() } catch {} }
            if ($tcp) { try { $tcp.Close() } catch {} }
        }
        if ($gwReady) { break }
    }

    if (-not $gwReady) {
        $gwLog = Join-Path $RootDir 'state\gateway.log'
        $tail = ''
        if (Test-Path -LiteralPath $gwLog -PathType Leaf) {
            $tail = (Get-Content -LiteralPath $gwLog -Tail 8 -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`r`n"
        }
        $msg = "网关在 6 秒内未监听 127.0.0.1:$Port。`r`n" + ($details -join "`r`n")
        if ($tail) { $msg += "`r`n--- state\gateway.log 末尾 ---`r`n$tail" }
        return [pscustomobject]@{ Ok = $false; Msg = $msg }
    }

    $details.Add("本地网关 127.0.0.1:$Port 已就绪（隧道建立连接约需 3-8 秒）。")
    return [pscustomobject]@{ Ok = $true; Msg = ($details -join "`r`n") }
}

$sbStop = {
    param([string]$RootDir, [int]$LauncherPid, [string]$GwTaskName, [string]$TnTaskName)
    $notes = New-Object System.Collections.Generic.List[string]

    # Best-effort unregister scheduled tasks only if they exist (never fail stop if AV/UAC blocks Task Scheduler)
    foreach ($n in @($GwTaskName, $TnTaskName)) {
        try {
            $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
            if ($t) {
                $t | Unregister-ScheduledTask -Confirm:$false -ErrorAction Stop
                $notes.Add("已卸载计划任务: $n")
            }
        } catch {
            $notes.Add("提示: 计划任务 $n 未能卸载 ($($_.Exception.Message))，如曾安装自启请手动运行 install-tasks.ps1 -Unregister。")
        }
    }

    $localCf = Join-Path $RootDir 'bin\cloudflared.exe'
    $cfBin = if (Test-Path -LiteralPath $localCf -PathType Leaf) {
        $localCf
    } else {
        $foundCf = Get-Command cloudflared -ErrorAction SilentlyContinue
        if ($foundCf) { $foundCf.Source } else { $null }
    }
    $filter = "Name='pythonw.exe' OR Name='python.exe' OR Name='cloudflared.exe' OR Name='pc-remote.exe'"
    $procs = @(Get-CimInstance Win32_Process -Filter $filter -ErrorAction SilentlyContinue | Where-Object {
        ($_.ProcessId -ne $LauncherPid) -and (
            ($cfBin -and $_.ExecutablePath -and ($_.ExecutablePath -ieq $cfBin)) -or
            ($_.CommandLine -like '*pc_remote._gateway_runner*') -or
            ($_.CommandLine -like '*pc_remote._tunnel_runner*') -or
            ($_.CommandLine -like '*pc_remote.cli*serve*') -or
            ($_.CommandLine -like '*pc-remote*serve*')
        )
    })

    $killed = 0
    foreach ($p in $procs) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            $killed++
        } catch {}
    }
    Start-Sleep -Milliseconds 350
    $notes.Insert(0, "已停止 MCP 服务（结束 $killed 个后台进程）。")
    return [pscustomobject]@{ Ok = $true; Msg = ($notes -join "`r`n") }
}

$sbTile = {
    param(
        [string]$RootDir,
        [string]$PythonExe,
        [string]$PrefsFile,
        [string]$Layout,
        [string]$Ratio,
        [string]$Browser,
        [string]$Account,
        [string]$BrowserProfile,
        [bool]$NoLaunch,
        [bool]$Linked
    )

    if (-not $PythonExe -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
        return [pscustomobject]@{ Ok = $false; Msg = '并排工作台失败：未找到本机 Python 解释器。' }
    }

    $argList = New-Object System.Collections.Generic.List[string]
    $argList.Add('-X')
    $argList.Add('utf8')
    $argList.Add('-m')
    $argList.Add('pc_remote._desktop_tile')
    $argList.Add('--json')
    $argList.Add('--prefs')
    $argList.Add("`"$PrefsFile`"")
    $argList.Add('--layout')
    $argList.Add($Layout)
    if ($Ratio) {
        $argList.Add('--ratio')
        $argList.Add($Ratio)
    }
    if ($Browser) {
        $argList.Add('--browser')
        $argList.Add($Browser)
    }
    if ($Account) {
        $argList.Add('--account')
        $argList.Add($Account)
    }
    if ($BrowserProfile) {
        $argList.Add('--profile')
        $argList.Add("`"$BrowserProfile`"")
    }
    if ($NoLaunch) {
        $argList.Add('--no-launch')
    }
    if ($Linked) {
        $argList.Add('--linked')
    } else {
        $argList.Add('--no-linked')
    }

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PythonExe
    $psi.Arguments = ($argList.ToArray() -join ' ')
    $psi.WorkingDirectory = $RootDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.EnvironmentVariables['PYTHONPATH'] = (Join-Path $RootDir 'src')
    $psi.EnvironmentVariables['PYTHONUTF8'] = '1'

    $p = [System.Diagnostics.Process]::Start($psi)
    try {
        $outTask = $p.StandardOutput.ReadToEndAsync()
        $errTask = $p.StandardError.ReadToEndAsync()
        $exited = $p.WaitForExit(18000)
        if (-not $exited) {
            try { $p.Kill() } catch {}
            return [pscustomobject]@{ Ok = $false; Msg = '并排工作台超时 (18s)，请稍后重试。' }
        }
        $p.WaitForExit()
        $stdout = $outTask.GetAwaiter().GetResult().Trim()
        $stderr = $errTask.GetAwaiter().GetResult().Trim()
    } finally {
        $p.Dispose()
    }

    if (-not $stdout) {
        $errLine = if ($stderr) { $stderr } else { '无返回输出' }
        return [pscustomobject]@{ Ok = $false; Msg = "并排工作台执行失败：$errLine" }
    }

    try {
        $res = $stdout | ConvertFrom-Json
    } catch {
        return [pscustomobject]@{ Ok = $false; Msg = "并排工作台输出解析失败：$stdout" }
    }

    $lines = New-Object System.Collections.Generic.List[string]
    $placedParts = New-Object System.Collections.Generic.List[string]
    foreach ($pl in @($res.placed)) {
        if ($null -eq $pl) { continue }
        $placedParts.Add("$($pl.label) ($($pl.slot[2])x$($pl.slot[3]))")
    }
    if ($res.ok) {
        $summary = if ($placedParts.Count -gt 0) { $placedParts.ToArray() -join ' | ' } else { '完成' }
        $linkTag = if ($res.linked_active) { ' [联动铺满已开启]' } else { '' }
        $lines.Add("已并排 [$($res.layout_label)] ($($res.ratio))：$summary$linkTag")
        if ($res.linked_active) {
            $lines.Add('联动铺满守护已启动：拖动窗口交界边将自动填满屏幕，关闭任一窗口后自动结束。')
        }
    } else {
        $errText = if ($res.error) { [string]$res.error } else { '未找到可排版的窗口' }
        $lines.Add("并排工作台未完成：$errText")
    }
    if ($res.launched -and @($res.launched).Count -gt 0) {
        $lines.Add('自动拉起：' + ((@($res.launched) | ForEach-Object { [string]$_ }) -join '、'))
    }
    if ($res.missing -and @($res.missing).Count -gt 0) {
        $lines.Add('未就绪窗口：' + ((@($res.missing) | ForEach-Object { [string]$_ }) -join '、'))
    }
    foreach ($w in @($res.warnings)) {
        if ($w) { $lines.Add("提示：$w") }
    }
    return [pscustomobject]@{ Ok = [bool]$res.ok; Msg = ($lines.ToArray() -join "`r`n") }
}

# Build resizable UI
$form = New-Object System.Windows.Forms.Form
$form.Text = 'PC Remote MCP 开关'
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'Sizable'
$form.MaximizeBox = $true
$form.MinimizeBox = $true
$form.ClientSize = New-Object System.Drawing.Size(590, 456)
$form.MinimumSize = New-Object System.Drawing.Size(560, 410)
$form.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9.5)
$form.BackColor = [System.Drawing.Color]::FromArgb(248, 249, 251)

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = 'pc-remote-mcp 控制台'
$lblTitle.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 12, [System.Drawing.FontStyle]::Bold)
$lblTitle.Location = New-Object System.Drawing.Point(20, 14)
$lblTitle.Size = New-Object System.Drawing.Size(550, 28)
$lblTitle.Anchor = 'Top, Left, Right'
$form.Controls.Add($lblTitle)

$lblUrl = New-Object System.Windows.Forms.Label
$lblUrl.Text = if ($script:publicUrl) { "端点: $($script:publicUrl)/mcp" } else { '端点: 未在 config.toml 配置 public_url' }
$lblUrl.ForeColor = [System.Drawing.Color]::FromArgb(95, 102, 114)
$lblUrl.Location = New-Object System.Drawing.Point(22, 42)
$lblUrl.Size = New-Object System.Drawing.Size(546, 20)
$lblUrl.Anchor = 'Top, Left, Right'
$form.Controls.Add($lblUrl)

$panel = New-Object System.Windows.Forms.Panel
$panel.Location = New-Object System.Drawing.Point(20, 68)
$panel.Size = New-Object System.Drawing.Size(550, 86)
$panel.BackColor = [System.Drawing.Color]::White
$panel.BorderStyle = 'FixedSingle'
$panel.Anchor = 'Top, Left, Right'
$form.Controls.Add($panel)

$lblGw = New-Object System.Windows.Forms.Label
$lblGw.Text = "○ 网关 (127.0.0.1:$($script:listenPort))：检测中..."
$lblGw.Location = New-Object System.Drawing.Point(14, 12)
$lblGw.Size = New-Object System.Drawing.Size(500, 20)
$lblGw.Anchor = 'Top, Left, Right'
$panel.Controls.Add($lblGw)

$lblTn = New-Object System.Windows.Forms.Label
$lblTn.Text = '○ 隧道 (cloudflared)：检测中...'
$lblTn.Location = New-Object System.Drawing.Point(14, 34)
$lblTn.Size = New-Object System.Drawing.Size(500, 20)
$lblTn.Anchor = 'Top, Left, Right'
$panel.Controls.Add($lblTn)

$lblProc = New-Object System.Windows.Forms.Label
$lblProc.Text = '后台进程：检测中...'
$lblProc.ForeColor = [System.Drawing.Color]::FromArgb(70, 75, 85)
$lblProc.Location = New-Object System.Drawing.Point(14, 56)
$lblProc.Size = New-Object System.Drawing.Size(500, 20)
$lblProc.Anchor = 'Top, Left, Right'
$panel.Controls.Add($lblProc)

# Primary Start / Stop buttons inside a 2-column TableLayoutPanel so resizing stays even
$tblPrimary = New-Object System.Windows.Forms.TableLayoutPanel
$tblPrimary.Location = New-Object System.Drawing.Point(20, 166)
$tblPrimary.Size = New-Object System.Drawing.Size(550, 44)
$tblPrimary.ColumnCount = 2
$tblPrimary.RowCount = 1
$tblPrimary.Anchor = 'Top, Left, Right'
[void]$tblPrimary.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, 50)))
[void]$tblPrimary.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, 50)))
$form.Controls.Add($tblPrimary)

$btnStart = New-Object System.Windows.Forms.Button
$btnStart.Text = '启动 MCP'
$btnStart.Dock = 'Fill'
$btnStart.Margin = New-Object System.Windows.Forms.Padding(0, 0, 6, 0)
$btnStart.BackColor = [System.Drawing.Color]::FromArgb(24, 134, 75)
$btnStart.ForeColor = [System.Drawing.Color]::White
$btnStart.FlatStyle = 'Flat'
$btnStart.FlatAppearance.BorderSize = 0
$btnStart.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 10, [System.Drawing.FontStyle]::Bold)
$tblPrimary.Controls.Add($btnStart, 0, 0)

$btnStop = New-Object System.Windows.Forms.Button
$btnStop.Text = '停止 MCP'
$btnStop.Dock = 'Fill'
$btnStop.Margin = New-Object System.Windows.Forms.Padding(6, 0, 0, 0)
$btnStop.BackColor = [System.Drawing.Color]::FromArgb(200, 56, 56)
$btnStop.ForeColor = [System.Drawing.Color]::White
$btnStop.FlatStyle = 'Flat'
$btnStop.FlatAppearance.BorderSize = 0
$btnStop.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 10, [System.Drawing.FontStyle]::Bold)
$tblPrimary.Controls.Add($btnStop, 1, 0)

# Secondary action bar (6 equal columns)
$tblTools = New-Object System.Windows.Forms.TableLayoutPanel
$tblTools.Location = New-Object System.Drawing.Point(20, 220)
$tblTools.Size = New-Object System.Drawing.Size(550, 34)
$tblTools.ColumnCount = 6
$tblTools.RowCount = 1
$tblTools.Anchor = 'Top, Left, Right'
for ($c = 0; $c -lt 6; $c++) {
    [void]$tblTools.ColumnStyles.Add((New-Object System.Windows.Forms.ColumnStyle([System.Windows.Forms.SizeType]::Percent, (100 / 6))))
}
$form.Controls.Add($tblTools)

$btnUi = New-Object System.Windows.Forms.Button
$btnUi.Text = '打开 /ui'
$btnUi.Dock = 'Fill'
$btnUi.Margin = New-Object System.Windows.Forms.Padding(0, 0, 3, 0)
$btnUi.Enabled = $false
$btnUi.Add_Click({ Start-Process "http://127.0.0.1:$($script:listenPort)/ui" })
$tblTools.Controls.Add($btnUi, 0, 0)

$PrefsPath = Join-Path $Root 'state\mcp-switch-prefs.json'
$BrowserModes = @('ask', 'chrome', 'edge', 'default')
$BrowserLabels = @('每次询问', 'Chrome (独立窗)', 'Edge (独立窗)', '系统默认浏览器')
$AccountValues = @('default', '0', '1', '2', '3', '4', '5', '6', '7', '8', '9')
$AccountLabels = @('默认 (/app)', '账号 0 (/u/0)', '账号 1 (/u/1)', '账号 2 (/u/2)', '账号 3 (/u/3)', '账号 4 (/u/4)', '账号 5 (/u/5)', '账号 6 (/u/6)', '账号 7 (/u/7)', '账号 8 (/u/8)', '账号 9 (/u/9)')
$TileLayouts = @('vscode_gemini', 'browser_vscode', 'triple')
$TileLayoutLabels = @(
    '双屏开发：左 VS Code + 右 Gemini 侧窗',
    '双屏刷题：左浏览器 + 右 VS Code',
    '三列工作台：左浏览器 + 中 VS Code + 右 Gemini 侧窗'
)
$TileLayoutRatios = @{
    vscode_gemini  = @('65:35', '60:40', '50:50', '40:60')
    browser_vscode = @('50:50', '45:55', '40:60', '60:40')
    triple         = @('30:40:30', '25:50:25', '33:34:33')
}
$script:suppressPrefSave = $false

function Get-SwitchPrefs {
    $browser = 'ask'
    $account = 'default'
    $profile = ''
    $tileLayout = 'vscode_gemini'
    $tileRatio = ''
    $tileLinked = $false
    try {
        if (Test-Path -LiteralPath $PrefsPath -PathType Leaf) {
            $obj = Get-Content -LiteralPath $PrefsPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($obj.PSObject.Properties['gemini_browser']) {
                $bVal = [string]$obj.gemini_browser
                if ($bVal -in $BrowserModes) { $browser = $bVal }
            }
            if ($obj.PSObject.Properties['gemini_account'] -and $null -ne $obj.gemini_account) {
                $aVal = ([string]$obj.gemini_account).Trim()
                if ($aVal -in $AccountValues) { $account = $aVal }
            }
            if ($obj.PSObject.Properties['browser_profile'] -and $null -ne $obj.browser_profile) {
                $profile = ([string]$obj.browser_profile).Trim()
            }
            if ($obj.PSObject.Properties['tile_layout'] -and $null -ne $obj.tile_layout) {
                $lVal = ([string]$obj.tile_layout).Trim()
                if ($lVal -in $TileLayouts) { $tileLayout = $lVal }
            }
            if ($obj.PSObject.Properties['tile_ratio'] -and $null -ne $obj.tile_ratio) {
                $tileRatio = ([string]$obj.tile_ratio).Trim()
            }
            if ($obj.PSObject.Properties['tile_linked'] -and $null -ne $obj.tile_linked) {
                $tileLinked = [bool]$obj.tile_linked
            }
        }
    } catch {}
    [pscustomobject]@{
        Browser    = $browser
        Account    = $account
        Profile    = $profile
        TileLayout = $tileLayout
        TileRatio  = $tileRatio
        TileLinked = $tileLinked
    }
}

function Save-SwitchPrefs {
    param(
        [string]$Browser,
        [string]$Account,
        [string]$Profile,
        [string]$TileLayout,
        [string]$TileRatio,
        [bool]$TileLinked
    )
    try {
        $cur = Get-SwitchPrefs
        $finalBrowser = if ($PSBoundParameters.ContainsKey('Browser') -and ($Browser -in $BrowserModes)) { $Browser } else { $cur.Browser }
        $finalAccount = if ($PSBoundParameters.ContainsKey('Account') -and ($Account -in $AccountValues)) { $Account } else { $cur.Account }
        $finalProfile = if ($PSBoundParameters.ContainsKey('Profile')) { $Profile } else { $cur.Profile }
        $finalLayout = if ($PSBoundParameters.ContainsKey('TileLayout') -and ($TileLayout -in $TileLayouts)) { $TileLayout } else { $cur.TileLayout }
        $finalRatio = if ($PSBoundParameters.ContainsKey('TileRatio')) { $TileRatio } else { $cur.TileRatio }
        $finalLinked = if ($PSBoundParameters.ContainsKey('TileLinked')) { $TileLinked } else { [bool]$cur.TileLinked }

        $dir = Split-Path -Parent $PrefsPath
        if (-not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Force -Path $dir | Out-Null
        }
        $payload = [ordered]@{
            gemini_browser = $finalBrowser
            gemini_account = $finalAccount
            tile_layout    = $finalLayout
            tile_linked    = $finalLinked
        }
        if ($finalRatio) {
            $payload.tile_ratio = $finalRatio
        }
        if ($finalProfile) {
            $payload.browser_profile = $finalProfile
        }
        $json = ($payload | ConvertTo-Json -Compress)
        [IO.File]::WriteAllText($PrefsPath, $json, [Text.UTF8Encoding]::new($false))
    } catch {}
}

$WatcherStatePath = Join-Path (Split-Path -Parent $PrefsPath) 'tile_watcher.json'

function Get-LinkedWatcherInfo {
    try {
        if (-not (Test-Path -LiteralPath $WatcherStatePath -PathType Leaf)) {
            return [pscustomobject]@{ Active = $false; Pid = 0; Layout = '' }
        }
        $obj = Get-Content -LiteralPath $WatcherStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        $wPid = if ($obj.PSObject.Properties['pid']) { [int]$obj.pid } else { 0 }
        $started = if ($obj.PSObject.Properties['started_at']) { [double]$obj.started_at } else { 0 }
        $nowUnix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $alive = if ($wPid -gt 0) {
            $null -ne (Get-Process -Id $wPid -ErrorAction SilentlyContinue)
        } else {
            ($nowUnix - $started) -lt 4
        }
        if (-not $alive) {
            Remove-Item -LiteralPath $WatcherStatePath -Force -ErrorAction SilentlyContinue
            return [pscustomobject]@{ Active = $false; Pid = 0; Layout = '' }
        }
        return [pscustomobject]@{
            Active = $true
            Pid    = $wPid
            Layout = if ($obj.PSObject.Properties['layout']) { [string]$obj.layout } else { '' }
        }
    } catch {
        return [pscustomobject]@{ Active = $false; Pid = 0; Layout = '' }
    }
}

function Stop-LinkedWatcherLocal {
    try {
        if (Test-Path -LiteralPath $WatcherStatePath -PathType Leaf) {
            Remove-Item -LiteralPath $WatcherStatePath -Force -ErrorAction SilentlyContinue
            return $true
        }
    } catch {}
    return $false
}

function Get-GeminiUrl([string]$AccountVal) {
    if ($AccountVal -match '^\d+$') {
        return "https://gemini.google.com/u/$AccountVal/app"
    }
    return 'https://gemini.google.com/app'
}

function Extract-ExeFromRegCommand([string]$RawCmd) {
    if (-not $RawCmd) { return $null }
    $t = $RawCmd.Trim()
    if ($t -match '^"([^"]+?\.exe)"') { return $Matches[1] }
    if ($t -match '^([^\s"]+?\.exe)(?:\s|$)') { return $Matches[1] }
    return $t.Trim('"')
}

function Find-InstalledBrowsers {
    $chromePath = $null
    $edgePath = $null

    $chromeCandidates = New-Object System.Collections.Generic.List[string]
    foreach ($regPath in @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
    )) {
        try {
            $val = (Get-ItemProperty -LiteralPath $regPath -ErrorAction SilentlyContinue).'(default)'
            if ($val) { $chromeCandidates.Add($val.Trim('"')) }
        } catch {}
    }
    foreach ($smiPath in @(
        'HKCU:\Software\Clients\StartMenuInternet\Google Chrome\shell\open\command',
        'HKLM:\Software\Clients\StartMenuInternet\Google Chrome\shell\open\command',
        'HKLM:\Software\WOW6432Node\Clients\StartMenuInternet\Google Chrome\shell\open\command'
    )) {
        try {
            $val = (Get-ItemProperty -LiteralPath $smiPath -ErrorAction SilentlyContinue).'(default)'
            $exe = Extract-ExeFromRegCommand $val
            if ($exe) { $chromeCandidates.Add($exe) }
        } catch {}
    }
    foreach ($p in @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
    )) { $chromeCandidates.Add($p) }
    foreach ($c in $chromeCandidates) {
        if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) { $chromePath = $c; break }
    }

    $edgeCandidates = New-Object System.Collections.Generic.List[string]
    foreach ($regPath in @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe'
    )) {
        try {
            $val = (Get-ItemProperty -LiteralPath $regPath -ErrorAction SilentlyContinue).'(default)'
            if ($val) { $edgeCandidates.Add($val.Trim('"')) }
        } catch {}
    }
    foreach ($smiPath in @(
        'HKCU:\Software\Clients\StartMenuInternet\Microsoft Edge\shell\open\command',
        'HKLM:\Software\Clients\StartMenuInternet\Microsoft Edge\shell\open\command',
        'HKLM:\Software\WOW6432Node\Clients\StartMenuInternet\Microsoft Edge\shell\open\command'
    )) {
        try {
            $val = (Get-ItemProperty -LiteralPath $smiPath -ErrorAction SilentlyContinue).'(default)'
            $exe = Extract-ExeFromRegCommand $val
            if ($exe) { $edgeCandidates.Add($exe) }
        } catch {}
    }
    foreach ($p in @(
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
    )) { $edgeCandidates.Add($p) }
    foreach ($e in $edgeCandidates) {
        if ($e -and (Test-Path -LiteralPath $e -PathType Leaf)) { $edgePath = $e; break }
    }

    [pscustomobject]@{ Chrome = $chromePath; Edge = $edgePath }
}

function Show-BrowserPickerDialog {
    param(
        [Parameter(Mandatory = $true)]
        $Installed,
        [string]$CurrentAccount = 'default'
    )

    $choices = New-Object System.Collections.Generic.List[object]
    $detectedNames = New-Object System.Collections.Generic.List[string]
    if ($Installed.Chrome) {
        $choices.Add([pscustomobject]@{ Mode = 'chrome'; Label = '使用 Chrome' })
        $detectedNames.Add('Chrome')
    }
    if ($Installed.Edge) {
        $choices.Add([pscustomobject]@{ Mode = 'edge'; Label = '使用 Edge' })
        $detectedNames.Add('Edge')
    }
    if ($choices.Count -eq 0) {
        $choices.Add([pscustomobject]@{ Mode = 'default'; Label = '使用系统默认浏览器' })
    }

    $dlg = New-Object System.Windows.Forms.Form
    $dlg.Text = '选择 Gemini 侧窗浏览器'
    $dlg.StartPosition = 'CenterParent'
    $dlg.FormBorderStyle = 'FixedDialog'
    $dlg.MaximizeBox = $false
    $dlg.MinimizeBox = $false
    $dlg.ClientSize = New-Object System.Drawing.Size(392, 178)
    $dlg.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9.5)

    $detectedHint = if ($detectedNames.Count -gt 0) {
        "当前已检测到：$($detectedNames.ToArray() -join '、')（新装浏览器下次会自动识别）"
    } else {
        '未检测到官方 Chrome 或 Edge，将通过系统默认浏览器打开'
    }

    $lbl = New-Object System.Windows.Forms.Label
    $lbl.Text = "请选择本次打开 Gemini 独立侧窗的浏览器：`r`n$detectedHint"
    $lbl.Location = New-Object System.Drawing.Point(18, 14)
    $lbl.Size = New-Object System.Drawing.Size(356, 48)
    $dlg.Controls.Add($lbl)

    $lblAcc = New-Object System.Windows.Forms.Label
    $lblAcc.Text = 'Google 账号:'
    $lblAcc.Location = New-Object System.Drawing.Point(18, 74)
    $lblAcc.Size = New-Object System.Drawing.Size(86, 20)
    $dlg.Controls.Add($lblAcc)

    $dlgCmbAcc = New-Object System.Windows.Forms.ComboBox
    $dlgCmbAcc.DropDownStyle = 'DropDownList'
    $dlgCmbAcc.Location = New-Object System.Drawing.Point(108, 70)
    $dlgCmbAcc.Size = New-Object System.Drawing.Size(134, 24)
    foreach ($label in $AccountLabels) { [void]$dlgCmbAcc.Items.Add($label) }
    $accIdx = [Array]::IndexOf($AccountValues, $CurrentAccount)
    $dlgCmbAcc.SelectedIndex = if ($accIdx -ge 0) { $accIdx } else { 0 }
    $dlg.Controls.Add($dlgCmbAcc)

    $lblAccPreview = New-Object System.Windows.Forms.Label
    $lblAccPreview.ForeColor = [System.Drawing.Color]::FromArgb(95, 102, 114)
    $lblAccPreview.Location = New-Object System.Drawing.Point(248, 74)
    $lblAccPreview.Size = New-Object System.Drawing.Size(128, 20)
    $lblAccPreview.Text = if ($CurrentAccount -match '^\d+$') { "/u/$CurrentAccount/app" } else { '/app' }
    $dlg.Controls.Add($lblAccPreview)

    $dlgCmbAcc.Add_SelectedIndexChanged({
        $v = if ($dlgCmbAcc.SelectedIndex -ge 0) { $AccountValues[$dlgCmbAcc.SelectedIndex] } else { 'default' }
        $lblAccPreview.Text = if ($v -match '^\d+$') { "/u/$v/app" } else { '/app' }
    })

    $script:pickedResult = $null
    $totalButtons = $choices.Count + 1
    $marginX = 18
    $gapX = 12
    $availW = 392 - ($marginX * 2) - ($gapX * ($totalButtons - 1))
    $btnW = [int][Math]::Floor($availW / $totalButtons)
    $firstBrowserBtn = $null

    for ($i = 0; $i -lt $choices.Count; $i++) {
        $ch = $choices[$i]
        $btn = New-Object System.Windows.Forms.Button
        $btn.Text = $ch.Label
        $btn.Tag = $ch.Mode
        $btn.Location = New-Object System.Drawing.Point(($marginX + $i * ($btnW + $gapX)), 120)
        $btn.Size = New-Object System.Drawing.Size($btnW, 36)
        $btn.Add_Click({
            param($s, $e)
            $selAcc = if ($dlgCmbAcc.SelectedIndex -ge 0) { $AccountValues[$dlgCmbAcc.SelectedIndex] } else { 'default' }
            $script:pickedResult = [pscustomobject]@{
                Mode    = [string]$s.Tag
                Account = $selAcc
            }
            $dlg.Close()
        })
        $dlg.Controls.Add($btn)
        if ($null -eq $firstBrowserBtn) { $firstBrowserBtn = $btn }
    }

    $bCancel = New-Object System.Windows.Forms.Button
    $bCancel.Text = '取消'
    $bCancel.Location = New-Object System.Drawing.Point(($marginX + $choices.Count * ($btnW + $gapX)), 120)
    $bCancel.Size = New-Object System.Drawing.Size($btnW, 36)
    $bCancel.Add_Click({ $script:pickedResult = $null; $dlg.Close() })
    $dlg.Controls.Add($bCancel)

    if ($firstBrowserBtn) { $dlg.AcceptButton = $firstBrowserBtn }
    $dlg.CancelButton = $bCancel

    [void]$dlg.ShowDialog($form)
    $dlg.Dispose()
    return $script:pickedResult
}

$btnGemini = New-Object System.Windows.Forms.Button
$btnGemini.Text = 'Gemini 侧窗'
$btnGemini.Dock = 'Fill'
$btnGemini.Margin = New-Object System.Windows.Forms.Padding(2, 0, 2, 0)
$btnGemini.Add_Click({
    try {
        $installed = Find-InstalledBrowsers
        $prefs = Get-SwitchPrefs
        $mode = if ($cmbBrowser -and $cmbBrowser.SelectedIndex -ge 0) { $BrowserModes[$cmbBrowser.SelectedIndex] } else { $prefs.Browser }
        $account = if ($cmbAccount -and $cmbAccount.SelectedIndex -ge 0) { $AccountValues[$cmbAccount.SelectedIndex] } else { $prefs.Account }

        if ($mode -eq 'ask') {
            $picked = Show-BrowserPickerDialog -Installed $installed -CurrentAccount $account
            if (-not $picked) { return }
            $mode = $picked.Mode
            if ($picked.Account -and ($picked.Account -ne $account)) {
                $account = $picked.Account
                Save-SwitchPrefs -Account $account
                $accIdx = [Array]::IndexOf($AccountValues, $account)
                if ($cmbAccount -and $accIdx -ge 0) {
                    $script:suppressPrefSave = $true
                    try { $cmbAccount.SelectedIndex = $accIdx } finally { $script:suppressPrefSave = $false }
                }
            }
        }

        $geminiUrl = Get-GeminiUrl $account

        if ($mode -eq 'default') {
            Start-Process $geminiUrl
            $lblStatusLine.Text = "已用系统默认浏览器打开 Gemini ($geminiUrl)"
            $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
            Append-Log "已按选择使用系统默认浏览器打开 $geminiUrl。"
            return
        }

        $targetExe = if ($mode -eq 'chrome') { $installed.Chrome } else { $installed.Edge }
        $targetName = if ($mode -eq 'chrome') { 'Chrome' } else { 'Edge' }

        if (-not $targetExe) {
            $lblStatusLine.Text = "未检测到官方 $targetName，请在下方下拉框切换浏览器"
            $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
            Append-Log "未在本机找到官方 $targetName 可执行文件，请在右侧下拉框改选其他浏览器。"
            return
        }

        $procName = if ($mode -eq 'chrome') { 'chrome' } else { 'msedge' }
        $launchArgs = New-Object System.Collections.Generic.List[string]
        if ($prefs.Profile) {
            $launchArgs.Add("--profile-directory=$($prefs.Profile)")
        }
        $launchArgs.Add('--new-window')
        $launchArgs.Add("--app=$geminiUrl")

        $launched = Start-Process -FilePath $targetExe -ArgumentList ($launchArgs.ToArray()) -PassThru
        $launchPid = if ($launched) { $launched.Id } else { 0 }
        $lblStatusLine.Text = "正在通过 $targetName 打开 Gemini 独立侧窗 (PID=$launchPid)..."
        $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(40, 90, 180)
        Append-Log "已通过 $targetName 启动 Gemini 独立应用窗口 (PID=$launchPid)：$geminiUrl"

        $checkCtx = [pscustomobject]@{
            Proc     = $launched
            ProcName = $procName
            Name     = $targetName
            Pid      = $launchPid
        }
        $focusTimer = New-Object System.Windows.Forms.Timer
        $focusTimer.Interval = 1400
        $focusTimer.Tag = $checkCtx
        [void]$script:focusTimers.Add($focusTimer)
        $focusTimer.Add_Tick({
            param($s, $e)
            $ctx = $s.Tag
            $s.Stop()
            [void]$script:focusTimers.Remove($s)
            $s.Dispose()
            try {
                if ($script:closing) { return }
                if ($ctx.Proc -and $ctx.Proc.HasExited -and $ctx.Proc.ExitCode -ne 0) {
                    $hex = ('0x{0:X8}' -f ($ctx.Proc.ExitCode -band 0xFFFFFFFF))
                    $lblStatusLine.Text = "$($ctx.Name) 侧窗异常退出 ($hex)，请重新生成快捷方式后重试"
                    $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
                    Append-Log "$($ctx.Name) 启动进程 (PID=$($ctx.Pid)) 异常退出，ExitCode=$($ctx.Proc.ExitCode) ($hex)。"
                    return
                }
                $wins = @(Get-Process -Name $ctx.ProcName -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 })
                $winPids = ($wins | Select-Object -ExpandProperty Id) -join ','
                if ($wins.Count -gt 0) {
                    [void](Try-ActivateWindow 'Google Gemini')
                    $lblStatusLine.Text = "已通过 $($ctx.Name) 打开 Gemini 独立侧窗 (窗口 PID: $winPids)"
                    $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
                    Append-Log "$($ctx.Name) 独立应用窗口已就绪（窗口 PID: $winPids）。"
                } else {
                    $lblStatusLine.Text = "$($ctx.Name) 进程已启动 (PID=$($ctx.Pid))，暂未检测到可见窗口"
                    $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(180, 90, 20)
                    Append-Log "提示：$($ctx.Name) 已触发启动 (PID=$($ctx.Pid))，1.4s 内未检测到可见窗口，请检查任务栏或安全软件拦截记录。"
                }
            } catch {} finally {
                if ($ctx -and $ctx.Proc) { try { $ctx.Proc.Dispose() } catch {} }
            }
        })
        $focusTimer.Start()
    } catch {
        $lblStatusLine.Text = '打开 Gemini 侧窗失败（详情见上方日志）'
        $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
        Append-Log "打开 Gemini 侧窗失败：$($_.Exception.Message)"
    }
})
$tblTools.Controls.Add($btnGemini, 1, 0)

function Show-WorkspaceTileDialog {
    param(
        [Parameter(Mandatory = $true)]
        $Installed,
        [Parameter(Mandatory = $true)]
        $Prefs
    )

    $dlg = New-Object System.Windows.Forms.Form
    $dlg.Text = '一键并排工作台'
    $dlg.StartPosition = 'CenterParent'
    $dlg.FormBorderStyle = 'FixedDialog'
    $dlg.MaximizeBox = $false
    $dlg.MinimizeBox = $false
    $dlg.ClientSize = New-Object System.Drawing.Size(446, 316)
    $dlg.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9.5)

    $lblHint = New-Object System.Windows.Forms.Label
    $lblHint.Text = '自动拉起缺失程序并像素级贴边对齐（均为原生窗口，排好后仍可自由拖动/改大小）：'
    $lblHint.ForeColor = [System.Drawing.Color]::FromArgb(75, 82, 94)
    $lblHint.Location = New-Object System.Drawing.Point(18, 12)
    $lblHint.Size = New-Object System.Drawing.Size(410, 36)
    $dlg.Controls.Add($lblHint)

    $lblLay = New-Object System.Windows.Forms.Label
    $lblLay.Text = '排版预设:'
    $lblLay.Location = New-Object System.Drawing.Point(18, 60)
    $lblLay.Size = New-Object System.Drawing.Size(74, 20)
    $dlg.Controls.Add($lblLay)

    $dlgCmbLayout = New-Object System.Windows.Forms.ComboBox
    $dlgCmbLayout.DropDownStyle = 'DropDownList'
    $dlgCmbLayout.Location = New-Object System.Drawing.Point(96, 56)
    $dlgCmbLayout.Size = New-Object System.Drawing.Size(332, 24)
    foreach ($label in $TileLayoutLabels) { [void]$dlgCmbLayout.Items.Add($label) }
    $layIdx = [Array]::IndexOf($TileLayouts, $Prefs.TileLayout)
    $dlgCmbLayout.SelectedIndex = if ($layIdx -ge 0) { $layIdx } else { 0 }
    $dlg.Controls.Add($dlgCmbLayout)

    $lblRat = New-Object System.Windows.Forms.Label
    $lblRat.Text = '分屏比例:'
    $lblRat.Location = New-Object System.Drawing.Point(18, 96)
    $lblRat.Size = New-Object System.Drawing.Size(74, 20)
    $dlg.Controls.Add($lblRat)

    $dlgCmbRatio = New-Object System.Windows.Forms.ComboBox
    $dlgCmbRatio.DropDownStyle = 'DropDownList'
    $dlgCmbRatio.Location = New-Object System.Drawing.Point(96, 92)
    $dlgCmbRatio.Size = New-Object System.Drawing.Size(128, 24)
    $dlg.Controls.Add($dlgCmbRatio)

    $populateRatios = {
        param([string]$PreferredRatio)
        $curLay = $TileLayouts[$dlgCmbLayout.SelectedIndex]
        $list = $TileLayoutRatios[$curLay]
        $dlgCmbRatio.Items.Clear()
        foreach ($r in $list) { [void]$dlgCmbRatio.Items.Add($r) }
        $rIdx = if ($PreferredRatio) { [Array]::IndexOf($list, $PreferredRatio) } else { -1 }
        $dlgCmbRatio.SelectedIndex = if ($rIdx -ge 0) { $rIdx } else { 0 }
    }
    & $populateRatios $Prefs.TileRatio
    $dlgCmbLayout.Add_SelectedIndexChanged({ & $populateRatios '' })

    $lblBr = New-Object System.Windows.Forms.Label
    $lblBr.Text = '浏览器:'
    $lblBr.Location = New-Object System.Drawing.Point(238, 96)
    $lblBr.Size = New-Object System.Drawing.Size(56, 20)
    $dlg.Controls.Add($lblBr)

    $bChoices = New-Object System.Collections.Generic.List[string]
    $bLabels = New-Object System.Collections.Generic.List[string]
    if ($Installed.Chrome) { $bChoices.Add('chrome'); $bLabels.Add('Chrome') }
    if ($Installed.Edge) { $bChoices.Add('edge'); $bLabels.Add('Edge') }
    if ($bChoices.Count -eq 0) { $bChoices.Add('auto'); $bLabels.Add('自动') }

    $dlgCmbBr = New-Object System.Windows.Forms.ComboBox
    $dlgCmbBr.DropDownStyle = 'DropDownList'
    $dlgCmbBr.Location = New-Object System.Drawing.Point(298, 92)
    $dlgCmbBr.Size = New-Object System.Drawing.Size(130, 24)
    foreach ($bl in $bLabels.ToArray()) { [void]$dlgCmbBr.Items.Add($bl) }
    $bIdx = [Array]::IndexOf($bChoices.ToArray(), $Prefs.Browser)
    $dlgCmbBr.SelectedIndex = if ($bIdx -ge 0) { $bIdx } else { 0 }
    $dlg.Controls.Add($dlgCmbBr)

    $lblAcc = New-Object System.Windows.Forms.Label
    $lblAcc.Text = 'Gemini 账号:'
    $lblAcc.Location = New-Object System.Drawing.Point(18, 132)
    $lblAcc.Size = New-Object System.Drawing.Size(78, 20)
    $dlg.Controls.Add($lblAcc)

    $dlgCmbAcc = New-Object System.Windows.Forms.ComboBox
    $dlgCmbAcc.DropDownStyle = 'DropDownList'
    $dlgCmbAcc.Location = New-Object System.Drawing.Point(96, 128)
    $dlgCmbAcc.Size = New-Object System.Drawing.Size(148, 24)
    foreach ($al in $AccountLabels) { [void]$dlgCmbAcc.Items.Add($al) }
    $aIdx = [Array]::IndexOf($AccountValues, $Prefs.Account)
    $dlgCmbAcc.SelectedIndex = if ($aIdx -ge 0) { $aIdx } else { 0 }
    $dlg.Controls.Add($dlgCmbAcc)

    $chkLinked = New-Object System.Windows.Forms.CheckBox
    $chkLinked.Text = '开启联动铺满（拖动交界自动填满，关闭任一窗自动结束）'
    $chkLinked.Checked = [bool]$Prefs.TileLinked
    $chkLinked.Location = New-Object System.Drawing.Point(18, 164)
    $chkLinked.Size = New-Object System.Drawing.Size(412, 24)
    $dlg.Controls.Add($chkLinked)

    $chkNoLaunch = New-Object System.Windows.Forms.CheckBox
    $chkNoLaunch.Text = '仅重排已打开窗口（不拉起新程序）'
    $chkNoLaunch.Location = New-Object System.Drawing.Point(18, 192)
    $chkNoLaunch.Size = New-Object System.Drawing.Size(360, 24)
    $dlg.Controls.Add($chkNoLaunch)

    $wInfo = Get-LinkedWatcherInfo
    $lblWatchState = New-Object System.Windows.Forms.Label
    $lblWatchState.Location = New-Object System.Drawing.Point(18, 226)
    $lblWatchState.Size = New-Object System.Drawing.Size(306, 22)
    if ($wInfo.Active) {
        $lblWatchState.Text = "联动状态：运行中 (PID=$($wInfo.Pid))，关任一窗自动停"
        $lblWatchState.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
    } else {
        $lblWatchState.Text = '联动状态：未运行（自由拖动模式）'
        $lblWatchState.ForeColor = [System.Drawing.Color]::FromArgb(95, 102, 114)
    }
    $dlg.Controls.Add($lblWatchState)

    $btnStopWatch = New-Object System.Windows.Forms.Button
    $btnStopWatch.Text = '停止联动'
    $btnStopWatch.Location = New-Object System.Drawing.Point(332, 222)
    $btnStopWatch.Size = New-Object System.Drawing.Size(96, 26)
    $btnStopWatch.Enabled = [bool]$wInfo.Active
    $btnStopWatch.Add_Click({
        [void](Stop-LinkedWatcherLocal)
        $btnStopWatch.Enabled = $false
        $lblWatchState.Text = '联动状态：已手动停止（恢复自由模式）'
        $lblWatchState.ForeColor = [System.Drawing.Color]::FromArgb(95, 102, 114)
        Append-Log '已手动停止联动铺满守护，窗口恢复自由拖动模式。'
    })
    $dlg.Controls.Add($btnStopWatch)

    $script:tileDialogResult = $null

    $bRun = New-Object System.Windows.Forms.Button
    $bRun.Text = '立即并排'
    $bRun.BackColor = [System.Drawing.Color]::FromArgb(24, 134, 75)
    $bRun.ForeColor = [System.Drawing.Color]::White
    $bRun.FlatStyle = 'Flat'
    $bRun.FlatAppearance.BorderSize = 0
    $bRun.Location = New-Object System.Drawing.Point(18, 262)
    $bRun.Size = New-Object System.Drawing.Size(134, 36)
    $bRun.Add_Click({
        $bArr = $bChoices.ToArray()
        $script:tileDialogResult = [pscustomobject]@{
            Action   = 'tile'
            Layout   = $TileLayouts[$dlgCmbLayout.SelectedIndex]
            Ratio    = [string]$dlgCmbRatio.SelectedItem
            Browser  = if ($dlgCmbBr.SelectedIndex -ge 0) { $bArr[$dlgCmbBr.SelectedIndex] } else { 'auto' }
            Account  = if ($dlgCmbAcc.SelectedIndex -ge 0) { $AccountValues[$dlgCmbAcc.SelectedIndex] } else { 'default' }
            NoLaunch = [bool]$chkNoLaunch.Checked
            Linked   = [bool]$chkLinked.Checked
        }
        $dlg.Close()
    })
    $dlg.Controls.Add($bRun)

    $bSc = New-Object System.Windows.Forms.Button
    $bSc.Text = '建桌面快捷方式'
    $bSc.Location = New-Object System.Drawing.Point(164, 262)
    $bSc.Size = New-Object System.Drawing.Size(146, 36)
    $bSc.Add_Click({
        $bArr = $bChoices.ToArray()
        $script:tileDialogResult = [pscustomobject]@{
            Action   = 'shortcut'
            Layout   = $TileLayouts[$dlgCmbLayout.SelectedIndex]
            Ratio    = [string]$dlgCmbRatio.SelectedItem
            Browser  = if ($dlgCmbBr.SelectedIndex -ge 0) { $bArr[$dlgCmbBr.SelectedIndex] } else { 'auto' }
            Account  = if ($dlgCmbAcc.SelectedIndex -ge 0) { $AccountValues[$dlgCmbAcc.SelectedIndex] } else { 'default' }
            NoLaunch = $false
            Linked   = [bool]$chkLinked.Checked
        }
        $dlg.Close()
    })
    $dlg.Controls.Add($bSc)

    $bCancel = New-Object System.Windows.Forms.Button
    $bCancel.Text = '取消'
    $bCancel.Location = New-Object System.Drawing.Point(322, 262)
    $bCancel.Size = New-Object System.Drawing.Size(106, 36)
    $bCancel.Add_Click({ $script:tileDialogResult = $null; $dlg.Close() })
    $dlg.Controls.Add($bCancel)

    $dlg.AcceptButton = $bRun
    $dlg.CancelButton = $bCancel

    [void]$dlg.ShowDialog($form)
    $dlg.Dispose()
    return $script:tileDialogResult
}

$btnTile = New-Object System.Windows.Forms.Button
$btnTile.Text = '并排工作台'
$btnTile.Dock = 'Fill'
$btnTile.Margin = New-Object System.Windows.Forms.Padding(2, 0, 2, 0)
$btnTile.Add_Click({
    if ($null -ne $script:actionTask) { return }
    try {
        $installed = Find-InstalledBrowsers
        $prefs = Get-SwitchPrefs
        $pick = Show-WorkspaceTileDialog -Installed $installed -Prefs $prefs
        if (-not $pick) { return }

        # 保存本次选中的布局、比例、联动开关与账号（同时同步主界面账号下拉框）
        Save-SwitchPrefs -TileLayout $pick.Layout -TileRatio $pick.Ratio -TileLinked $pick.Linked -Account $pick.Account
        $accIdx = [Array]::IndexOf($AccountValues, $pick.Account)
        if ($cmbAccount -and $accIdx -ge 0) {
            $script:suppressPrefSave = $true
            try { $cmbAccount.SelectedIndex = $accIdx } finally { $script:suppressPrefSave = $false }
        }

        if ($pick.Action -eq 'shortcut') {
            $wsRes = New-WorkspaceDesktopShortcut -Name $WorkspaceShortcutName
            $linkText = if ($pick.Linked) { '联动铺满=开' } else { '联动铺满=关' }
            $lblStatusLine.Text = "已创建桌面工作台图标: $WorkspaceShortcutName.lnk"
            $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
            Append-Log "已创建桌面工作台快捷方式：$($wsRes.Path)（当前预设：$($pick.Layout) / $($pick.Ratio) / $linkText）"
            return
        }

        $basePy = Resolve-BasePython $false
        if (-not $basePy) {
            $basePy = Join-Path $Root '.venv\Scripts\python.exe'
        }
        Set-Busy $true
        $script:actionName = '并排工作台'
        $script:actionStartedAt = Get-Date
        $lblStatusLine.Text = "正在并排工作台 ($($pick.Ratio))..."
        $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(40, 90, 180)
        Append-Log "开始执行并排工作台（预设=$($pick.Layout)，比例=$($pick.Ratio)，联动铺满=$($pick.Linked)，浏览器=$($pick.Browser)，账号=$($pick.Account)）..."
        $script:actionTask = Start-BgTask $sbTile @{
            RootDir        = $Root
            PythonExe      = $basePy
            PrefsFile      = $PrefsPath
            Layout         = $pick.Layout
            Ratio          = $pick.Ratio
            Browser        = $pick.Browser
            Account        = $pick.Account
            BrowserProfile = $prefs.Profile
            NoLaunch       = $pick.NoLaunch
            Linked         = $pick.Linked
        }
    } catch {
        Set-Busy $false
        $lblStatusLine.Text = '并排工作台启动失败（详情见上方日志）'
        $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
        Append-Log "并排工作台失败：$($_.Exception.Message)"
    }
})
$tblTools.Controls.Add($btnTile, 2, 0)

$btnPair = New-Object System.Windows.Forms.Button
$btnPair.Text = '生成配对码'
$btnPair.Dock = 'Fill'
$btnPair.Margin = New-Object System.Windows.Forms.Padding(2, 0, 2, 0)
$btnPair.Add_Click({
    if (-not (Test-Path -LiteralPath $PcRemoteExe -PathType Leaf)) {
        $lblStatusLine.Text = '未找到 pc-remote.exe（请先运行 uv sync --extra dev）'
        $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
        Append-Log "生成配对码失败：未找到 $PcRemoteExe，请先在仓库根目录运行 uv sync --extra dev。"
        return
    }
    if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
        $lblStatusLine.Text = '未找到配置文件（请先运行 pc-remote init）'
        $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
        Append-Log "生成配对码失败：未找到配置文件 $ConfigPath，请先运行 pc-remote init。"
        return
    }
    $escExe = $PcRemoteExe.Replace("'", "''")
    $escCfg = $ConfigPath.Replace("'", "''")
    Start-Process -FilePath 'powershell.exe' -ArgumentList @(
        '-NoExit', '-NoProfile', '-Command',
        "& '$escExe' pair --config '$escCfg'"
    )
})
$tblTools.Controls.Add($btnPair, 3, 0)

$btnTest = New-Object System.Windows.Forms.Button
$btnTest.Text = '公网自检'
$btnTest.Dock = 'Fill'
$btnTest.Margin = New-Object System.Windows.Forms.Padding(2, 0, 2, 0)
$btnTest.Add_Click({
    $testArgs = @(
        '-NoExit', '-NoProfile', '-ExecutionPolicy', 'Bypass',
        '-File', "`"$SelftestScript`"",
        '-Config', "`"$ConfigPath`""
    )
    if ($script:publicUrl) { $testArgs += @('-PublicUrl', "`"$($script:publicUrl)`"") }
    Start-Process -FilePath 'powershell.exe' -ArgumentList $testArgs
})
$tblTools.Controls.Add($btnTest, 4, 0)

$btnRefresh = New-Object System.Windows.Forms.Button
$btnRefresh.Text = '刷新状态'
$btnRefresh.Dock = 'Fill'
$btnRefresh.Margin = New-Object System.Windows.Forms.Padding(3, 0, 0, 0)
$tblTools.Controls.Add($btnRefresh, 5, 0)

# Log header + browser & account preference selectors + copy button
$initPrefs = Get-SwitchPrefs

$lblLogHeader = New-Object System.Windows.Forms.Label
$lblLogHeader.Text = '运行日志:'
$lblLogHeader.ForeColor = [System.Drawing.Color]::FromArgb(80, 86, 98)
$lblLogHeader.Location = New-Object System.Drawing.Point(20, 267)
$lblLogHeader.Size = New-Object System.Drawing.Size(66, 20)
$lblLogHeader.Anchor = 'Top, Left'
$form.Controls.Add($lblLogHeader)

$lblBrowserPref = New-Object System.Windows.Forms.Label
$lblBrowserPref.Text = '侧窗:'
$lblBrowserPref.ForeColor = [System.Drawing.Color]::FromArgb(80, 86, 98)
$lblBrowserPref.Location = New-Object System.Drawing.Point(166, 267)
$lblBrowserPref.Size = New-Object System.Drawing.Size(38, 20)
$lblBrowserPref.Anchor = 'Top, Right'
$form.Controls.Add($lblBrowserPref)

$cmbBrowser = New-Object System.Windows.Forms.ComboBox
$cmbBrowser.DropDownStyle = 'DropDownList'
$cmbBrowser.Location = New-Object System.Drawing.Point(206, 263)
$cmbBrowser.Size = New-Object System.Drawing.Size(126, 24)
$cmbBrowser.Anchor = 'Top, Right'
foreach ($label in $BrowserLabels) { [void]$cmbBrowser.Items.Add($label) }
$initIdx = [Array]::IndexOf($BrowserModes, $initPrefs.Browser)
$cmbBrowser.SelectedIndex = if ($initIdx -ge 0) { $initIdx } else { 0 }
$cmbBrowser.Add_SelectedIndexChanged({
    if ($script:suppressPrefSave) { return }
    if ($cmbBrowser.SelectedIndex -ge 0) {
        $m = $BrowserModes[$cmbBrowser.SelectedIndex]
        Save-SwitchPrefs -Browser $m
        Append-Log "已记住本机侧窗浏览器：$($BrowserLabels[$cmbBrowser.SelectedIndex])"
    }
})
$form.Controls.Add($cmbBrowser)

$lblAccountPref = New-Object System.Windows.Forms.Label
$lblAccountPref.Text = '账号:'
$lblAccountPref.ForeColor = [System.Drawing.Color]::FromArgb(80, 86, 98)
$lblAccountPref.Location = New-Object System.Drawing.Point(338, 267)
$lblAccountPref.Size = New-Object System.Drawing.Size(38, 20)
$lblAccountPref.Anchor = 'Top, Right'
$form.Controls.Add($lblAccountPref)

$cmbAccount = New-Object System.Windows.Forms.ComboBox
$cmbAccount.DropDownStyle = 'DropDownList'
$cmbAccount.Location = New-Object System.Drawing.Point(378, 263)
$cmbAccount.Size = New-Object System.Drawing.Size(106, 24)
$cmbAccount.Anchor = 'Top, Right'
foreach ($label in $AccountLabels) { [void]$cmbAccount.Items.Add($label) }
$initAccIdx = [Array]::IndexOf($AccountValues, $initPrefs.Account)
$cmbAccount.SelectedIndex = if ($initAccIdx -ge 0) { $initAccIdx } else { 0 }
$cmbAccount.Add_SelectedIndexChanged({
    if ($script:suppressPrefSave) { return }
    if ($cmbAccount.SelectedIndex -ge 0) {
        $a = $AccountValues[$cmbAccount.SelectedIndex]
        Save-SwitchPrefs -Account $a
        Append-Log "已记住本机 Gemini 账号：$(Get-GeminiUrl $a)"
    }
})
$form.Controls.Add($cmbAccount)

$btnCopy = New-Object System.Windows.Forms.Button
$btnCopy.Text = '复制信息'
$btnCopy.Location = New-Object System.Drawing.Point(492, 262)
$btnCopy.Size = New-Object System.Drawing.Size(78, 25)
$btnCopy.Anchor = 'Top, Right'
$form.Controls.Add($btnCopy)

# Resizable, scrollable, copyable multiline log box
$txtLog = New-Object System.Windows.Forms.TextBox
$txtLog.Multiline = $true
$txtLog.ReadOnly = $true
$txtLog.WordWrap = $true
$txtLog.ScrollBars = 'Vertical'
$txtLog.BackColor = [System.Drawing.Color]::White
$txtLog.ForeColor = [System.Drawing.Color]::FromArgb(30, 35, 45)
$txtLog.Font = New-Object System.Drawing.Font('Consolas', 9)
$txtLog.Location = New-Object System.Drawing.Point(20, 294)
$txtLog.Size = New-Object System.Drawing.Size(550, 124)
$txtLog.Anchor = 'Top, Bottom, Left, Right'
$form.Controls.Add($txtLog)

$lblStatusLine = New-Object System.Windows.Forms.Label
$lblStatusLine.Text = '就绪'
$lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(95, 102, 114)
$lblStatusLine.Location = New-Object System.Drawing.Point(20, 426)
$lblStatusLine.Size = New-Object System.Drawing.Size(550, 20)
$lblStatusLine.Anchor = 'Bottom, Left, Right'
$form.Controls.Add($lblStatusLine)

function Append-Log([string]$Text) {
    if (-not $Text) { return }
    $ts = Get-Date -Format 'HH:mm:ss'
    $entry = "[$ts] $Text"
    if ($txtLog.TextLength -gt 0) {
        $txtLog.AppendText("`r`n$entry")
    } else {
        $txtLog.Text = $entry
    }
    $txtLog.SelectionStart = $txtLog.TextLength
    $txtLog.ScrollToCaret()
}

$btnCopy.Add_Click({
    if ($txtLog.Text) {
        try {
            [System.Windows.Forms.Clipboard]::SetText($txtLog.Text)
            $lblStatusLine.Text = '已复制信息到剪贴板 (' + (Get-Date -Format 'HH:mm:ss') + ')'
            $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
        } catch {}
    }
})

function Refresh-ConfigSettings {
    $latest = Get-ConfigSettings
    $script:publicUrl = $latest.PublicUrl
    $script:listenPort = $latest.Port
    $lblUrl.Text = if ($script:publicUrl) { "端点: $($script:publicUrl)/mcp" } else { '端点: 未在 config.toml 配置 public_url' }
}

function Apply-Status($st, [bool]$isManual) {
    if ($null -eq $st) {
        if ($isManual) {
            $lblStatusLine.Text = '刷新失败：未能读取状态'
            $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
        }
        return
    }
    $gwPidText = if ($st.GatewayPids -and $st.GatewayPids.Count -gt 0) { ' (PID: ' + ($st.GatewayPids -join ',') + ')' } else { '' }
    if ($st.GatewayOk) {
        $lblGw.Text = "● 网关 (127.0.0.1:$($script:listenPort))：运行中$gwPidText"
        $lblGw.ForeColor = [System.Drawing.Color]::FromArgb(20, 130, 65)
    } elseif ($st.GatewayProc) {
        $lblGw.Text = "◐ 网关 (127.0.0.1:$($script:listenPort))：启动中...$gwPidText"
        $lblGw.ForeColor = [System.Drawing.Color]::FromArgb(190, 110, 20)
    } else {
        $lblGw.Text = "○ 网关 (127.0.0.1:$($script:listenPort))：已停止"
        $lblGw.ForeColor = [System.Drawing.Color]::FromArgb(165, 50, 50)
    }

    $tnParts = New-Object System.Collections.Generic.List[string]
    if ($st.CloudflaredPids -and $st.CloudflaredPids.Count -gt 0) { $tnParts.Add('cf: ' + ($st.CloudflaredPids -join ',')) }
    if ($st.TunnelRunnerPids -and $st.TunnelRunnerPids.Count -gt 0) { $tnParts.Add('守护: ' + ($st.TunnelRunnerPids -join ',')) }
    $tnPidText = if ($tnParts.Count -gt 0) { ' (' + ($tnParts -join ' | ') + ')' } else { '' }

    if ($st.TunnelUp) {
        $lblTn.Text = "● 隧道 (cloudflared)：运行中$tnPidText"
        $lblTn.ForeColor = [System.Drawing.Color]::FromArgb(20, 130, 65)
    } elseif ($st.TunnelRunner) {
        $lblTn.Text = "◐ 隧道 (cloudflared)：连接/重连中...$tnPidText"
        $lblTn.ForeColor = [System.Drawing.Color]::FromArgb(190, 110, 20)
    } else {
        $lblTn.Text = '○ 隧道 (cloudflared)：已停止'
        $lblTn.ForeColor = [System.Drawing.Color]::FromArgb(165, 50, 50)
    }

    $lblProc.Text = "运行模式：纯用户态后台进程（关联进程数: $($st.ProcCount)，检测时间: $($st.CheckedAt)）"
    $btnUi.Enabled = [bool]$st.GatewayOk

    if ($isManual) {
        $gwLabel = if ($st.GatewayOk) { "运行中$gwPidText" } else { '已停止' }
        $tnLabel = if ($st.TunnelUp) { "运行中$tnPidText" } else { '已停止' }
        $lblStatusLine.Text = "状态已刷新 ($($st.CheckedAt))：网关 $gwLabel / 隧道 $tnLabel"
        $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(20, 125, 65)
        Append-Log "刷新状态：网关=$gwLabel，隧道=$tnLabel，后台进程数=$($st.ProcCount)"
    }
}

function Set-Busy([bool]$busy) {
    $btnStart.Enabled = -not $busy
    $btnStop.Enabled = -not $busy
    $btnRefresh.Enabled = -not $busy
    $btnTile.Enabled = -not $busy
}

function Trigger-StatusPoll([bool]$manual = $false) {
    if ($script:closing) { return }
    if ($null -ne $script:statusTask) {
        if ($manual) { $script:statusManual = $true }
        return
    }
    $script:lastPollAt = Get-Date
    $script:statusStartedAt = Get-Date
    $script:statusManual = $manual
    if ($manual) {
        Refresh-ConfigSettings
        $btnRefresh.Enabled = $false
        $lblStatusLine.Text = '正在刷新状态...'
        $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(40, 90, 180)
    }
    $script:statusTask = Start-BgTask $sbStatus @{
        RootDir     = $Root
        LauncherPid = $PID
        Port        = $script:listenPort
    }
}

$btnStart.Add_Click({
    if ($null -ne $script:actionTask) { return }
    Refresh-ConfigSettings
    Set-Busy $true
    $script:actionName = '启动 MCP'
    $script:actionStartedAt = Get-Date
    $lblStatusLine.Text = '正在启动 MCP...'
    $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(40, 90, 180)
    Append-Log '开始启动 MCP（纯用户态静默后台启动）...'
    $script:actionTask = Start-BgTask $sbStart @{
        RootDir     = $Root
        CfgPath     = $ConfigPath
        PywPath     = $PywExe
        Port        = $script:listenPort
        LauncherPid = $PID
    }
})

$btnStop.Add_Click({
    if ($null -ne $script:actionTask) { return }
    Set-Busy $true
    $script:actionName = '停止 MCP'
    $script:actionStartedAt = Get-Date
    $lblStatusLine.Text = '正在停止 MCP...'
    $lblStatusLine.ForeColor = [System.Drawing.Color]::FromArgb(180, 90, 20)
    Append-Log '开始停止 MCP...'
    $script:actionTask = Start-BgTask $sbStop @{
        RootDir     = $Root
        LauncherPid = $PID
        GwTaskName  = $GatewayTask
        TnTaskName  = $TunnelTask
    }
})

$btnRefresh.Add_Click({
    Trigger-StatusPoll $true
})

# Fast non-blocking UI pump timer (200ms) with timeout guard on status polls
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 200
$timer.Add_Tick({
    if ($script:closing) { return }

    # 1. Check completed start/stop action
    if ($null -ne $script:actionTask) {
        if ($script:actionTask.Async.IsCompleted) {
            $res = $null
            $errMsg = $null
            try {
                $out = $script:actionTask.PS.EndInvoke($script:actionTask.Async)
                if ($out -and $out.Count -gt 0) { $res = $out[$out.Count - 1] }
                if (-not $res -and $script:actionTask.PS.Streams.Error.Count -gt 0) {
                    $errMsg = ($script:actionTask.PS.Streams.Error | Out-String).Trim()
                }
            } catch {
                $errMsg = $_.Exception.Message
            } finally {
                Dispose-BgTask $script:actionTask
                $script:actionTask = $null
            }
            Set-Busy $false
            if ($errMsg) {
                $lblStatusLine.Text = "$($script:actionName) 失败（详情见上方日志）"
                $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
                Append-Log "$($script:actionName) 失败：`r`n$errMsg"
            } elseif ($res) {
                $firstLine = ($res.Msg -split "`r?`n")[0]
                $lblStatusLine.Text = $firstLine
                $lblStatusLine.ForeColor = if ($res.Ok) {
                    [System.Drawing.Color]::FromArgb(20, 125, 65)
                } else {
                    [System.Drawing.Color]::Firebrick
                }
                Append-Log $res.Msg
            }
            $script:lastPollAt = [DateTime]::MinValue
            Trigger-StatusPoll $false
        } else {
            $secs = [int]((Get-Date) - $script:actionStartedAt).TotalSeconds
            $lblStatusLine.Text = "正在$($script:actionName)... (${secs}s)"
        }
    }

    # 2. Check completed (or timed-out) status poll
    if ($null -ne $script:statusTask) {
        $elapsed = ((Get-Date) - $script:statusStartedAt).TotalSeconds
        if ($script:statusTask.Async.IsCompleted) {
            $st = $null
            $wasManual = $script:statusManual
            try {
                $out = $script:statusTask.PS.EndInvoke($script:statusTask.Async)
                if ($out -and $out.Count -gt 0) { $st = $out[$out.Count - 1] }
            } catch {
                $st = $null
            } finally {
                Dispose-BgTask $script:statusTask
                $script:statusTask = $null
                $script:statusManual = $false
            }
            if ($null -eq $script:actionTask) { $btnRefresh.Enabled = $true }
            Apply-Status $st $wasManual
        } elseif ($elapsed -ge 8) {
            # Timeout guard: never let a stuck WMI query freeze future refreshes
            $wasManual = $script:statusManual
            Dispose-BgTask $script:statusTask
            $script:statusTask = $null
            $script:statusManual = $false
            if ($null -eq $script:actionTask) { $btnRefresh.Enabled = $true }
            if ($wasManual) {
                $lblStatusLine.Text = '状态检测超时 (8s)，已自动复位，可重试'
                $lblStatusLine.ForeColor = [System.Drawing.Color]::Firebrick
                Append-Log '状态检测超时 (8s)，已自动复位。'
            }
        }
    }

    # 3. Periodic poll every 3s when idle
    if ($null -eq $script:actionTask -and $null -eq $script:statusTask) {
        if (((Get-Date) - $script:lastPollAt).TotalSeconds -ge 3) {
            Trigger-StatusPoll $false
        }
    }
})

$form.Add_Shown({
    Append-Log "就绪。配置文件: $ConfigPath"
    Trigger-StatusPoll $false
    $timer.Start()
})
$form.Add_FormClosing({
    $script:closing = $true
    try { $timer.Stop() } catch {}
    try {
        foreach ($ft in $script:focusTimers.ToArray()) {
            try { $ft.Stop() } catch {}
            try {
                if ($ft.Tag -and $ft.Tag.Proc) { $ft.Tag.Proc.Dispose() }
            } catch {}
            try { $ft.Dispose() } catch {}
        }
        $script:focusTimers.Clear()
    } catch {}
    try { Dispose-BgTask $script:statusTask } catch {}
    try { Dispose-BgTask $script:actionTask } catch {}
    $script:statusTask = $null
    $script:actionTask = $null
})

try {
    [void]$form.ShowDialog()
} finally {
    try { $singleMutex.ReleaseMutex() } catch {}
    try { $singleMutex.Dispose() } catch {}
}

param(
    [string]$BusDir = "D:\gemini-bridge-bus",
    [switch]$Foreground,
    [switch]$InstallStartup,
    [switch]$UninstallStartup,
    [switch]$NoTaskScheduler
)

$ErrorActionPreference = "Stop"
$ToolsDir = $PSScriptRoot
$DaemonPy = Join-Path $ToolsDir "bridge_daemon.py"
$CtlPy = Join-Path $ToolsDir "bridge_ctl.py"
$PidFile = Join-Path $BusDir "daemon.pid"
$ConfigFile = Join-Path $BusDir "bridge_config.json"
$TaskName = "GeminiBridgeDaemon"

function Get-BridgeEndpoint {
    $hostAddr = "127.0.0.1"
    $port = 18765
    if (Test-Path $ConfigFile) {
        try {
            $cfg = Get-Content $ConfigFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cfg.host) { $hostAddr = [string]$cfg.host }
            if ($cfg.port) { $port = [int]$cfg.port }
        } catch {}
    }
    return "http://${hostAddr}:${port}"
}

function Test-BridgePing {
    param([string]$Endpoint)
    try {
        $req = [System.Net.HttpWebRequest]::Create("$Endpoint/api/ping")
        $req.Method = "GET"
        $req.Timeout = 2000
        $req.ReadWriteTimeout = 2000
        $req.Proxy = $null
        $resp = $req.GetResponse()
        try {
            return ([int]$resp.StatusCode -eq 200)
        } finally {
            $resp.Close()
        }
    } catch {
        return $false
    }
}

function Resolve-PythonwPath {
    try {
        $pyw = (& py -3 -c "import pathlib, sys; p = pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.is_file() else '')" 2>$null | Select-Object -First 1)
        if ($pyw -and (Test-Path $pyw.Trim())) {
            return $pyw.Trim()
        }
    } catch {}
    return ""
}

function Test-MatchingScheduledTask {
    param([string]$TargetBusDir, [string]$TargetDaemonPy)
    try {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $task) { return $false }
        $act = $task.Actions | Select-Object -First 1
        if (-not $act -or -not $act.Arguments) { return $false }
        $argsNorm = [string]$act.Arguments
        $busNorm = (Resolve-Path $TargetBusDir -ErrorAction SilentlyContinue)
        $busStr = if ($busNorm) { $busNorm.Path } else { $TargetBusDir }
        return ($argsNorm.IndexOf($TargetDaemonPy, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and `
               ($argsNorm.IndexOf($busStr, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
    } catch {
        return $false
    }
}

if (-not (Test-Path $BusDir)) {
    New-Item -ItemType Directory -Path $BusDir -Force | Out-Null
}

if ($UninstallStartup) {
    & py -3 $CtlPy --bus $BusDir autostart uninstall
    exit $LASTEXITCODE
}

if ($InstallStartup) {
    & py -3 $CtlPy --bus $BusDir autostart install
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] 注册开机自启计划任务失败。" -ForegroundColor Red
        exit $LASTEXITCODE
    }
    Write-Host "[OK] 已注册 Windows 登录自启计划任务 ($TaskName)" -ForegroundColor Green
}

$endpoint = Get-BridgeEndpoint

# Check if already listening (even if daemon.pid is missing or stale)
if (Test-BridgePing -Endpoint $endpoint) {
    $livePid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $livePid) { $livePid = "?" }
    Write-Host "[OK] Gemini Bridge v2 守护进程已在运行 (PID=$livePid, $endpoint)" -ForegroundColor Green
    & py -3 $CtlPy --bus $BusDir token
    exit 0
}

if ($Foreground) {
    Write-Host "=== 启动 Gemini Bridge v2（前台模式，Ctrl+C 退出）===" -ForegroundColor Cyan
    & py -3 $DaemonPy --bus $BusDir
    exit $LASTEXITCODE
}

$outLog = Join-Path $BusDir "logs\stdout.log"
$errLog = Join-Path $BusDir "logs\stderr.log"
New-Item -ItemType Directory -Path (Join-Path $BusDir "logs") -Force | Out-Null

$launchMethod = "direct"
$proc = $null
$hasMatchingTask = (-not $NoTaskScheduler) -and (Test-MatchingScheduledTask -TargetBusDir $BusDir -TargetDaemonPy $DaemonPy)

if ($hasMatchingTask) {
    try {
        Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $launchMethod = "task_scheduler"
    } catch {
        $hasMatchingTask = $false
    }
}

if (-not $hasMatchingTask) {
    $pythonwExe = Resolve-PythonwPath
    if ($pythonwExe) {
        $proc = Start-Process -FilePath $pythonwExe `
            -ArgumentList @("`"$DaemonPy`"", "--bus", "`"$BusDir`"") `
            -WorkingDirectory $ToolsDir `
            -WindowStyle Hidden `
            -PassThru
    } else {
        $proc = Start-Process -FilePath "py" `
            -ArgumentList @("-3", "`"$DaemonPy`"", "--bus", "`"$BusDir`"") `
            -WorkingDirectory $ToolsDir `
            -WindowStyle Hidden `
            -RedirectStandardOutput $outLog `
            -RedirectStandardError $errLog `
            -PassThru
    }
}

$ready = $false
$deadline = [DateTime]::UtcNow.AddSeconds(8)
while ([DateTime]::UtcNow -lt $deadline) {
    $endpoint = Get-BridgeEndpoint
    if (Test-BridgePing -Endpoint $endpoint) {
        $ready = $true
        break
    }
    if ($proc -and $proc.HasExited) {
        break
    }
    Start-Sleep -Milliseconds 250
}

if (-not $ready) {
    Write-Host "[ERROR] 守护进程启动失败或 8 秒内未响应 /api/ping，错误日志:" -ForegroundColor Red
    Get-Content $errLog -Tail 30 -ErrorAction SilentlyContinue
    exit 1
}

$realPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
if (-not $realPid -and $proc) { $realPid = $proc.Id }
if (-not $realPid) { $realPid = "?" }

$modeHint = if ($launchMethod -eq "task_scheduler") { "Task Scheduler 持久托管" } else { "直接后台拉起" }
Write-Host "=== Gemini Bridge v2 自动桥接守护进程已启动 (PID=$realPid, $endpoint, $modeHint) ===" -ForegroundColor Green
& py -3 $CtlPy --bus $BusDir token
Write-Host ""
if ($launchMethod -ne "task_scheduler") {
    Write-Host "提示：运行 start_bridge.ps1 -InstallStartup 可注册开机自启，彻底避免终端/IDE 关闭或重启后失联。" -ForegroundColor Yellow
}
Write-Host "提示：复制上面的 token 到 Edge/Chrome 扩展弹窗中配对一次即可。" -ForegroundColor Cyan
Write-Host "查看状态：py -3 `"$CtlPy`" status"
Write-Host "停止服务：powershell -File `"$ToolsDir\stop_bridge.ps1`""

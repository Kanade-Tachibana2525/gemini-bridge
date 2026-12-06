param(
    [string]$BusDir = "D:\gemini-bridge-bus"
)

$ToolsDir = $PSScriptRoot
$CtlPy = Join-Path $ToolsDir "bridge_ctl.py"
$PidFile = Join-Path $BusDir "daemon.pid"

# Prefer graceful /api/ctl/shutdown via bridge_ctl down
if (Test-Path $CtlPy) {
    py -3 $CtlPy --bus $BusDir down
    if ($LASTEXITCODE -eq 0) {
        exit 0
    }
}

if (-not (Test-Path $PidFile)) {
    Write-Host "[INFO] 未找到 daemon.pid，守护进程可能未运行。" -ForegroundColor Yellow
    exit 0
}

$pidVal = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
if ($pidVal -and ($pidVal -match '^\d+$')) {
    $pidNum = [int]$pidVal
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $pidNum" -ErrorAction SilentlyContinue
    if ($cim -and $cim.CommandLine -and ($cim.CommandLine -match 'bridge_daemon\.py')) {
        Stop-Process -Id $pidNum -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] 已强制停止 Gemini Bridge v2 守护进程 (PID=$pidNum)" -ForegroundColor Green
    } elseif ($cim) {
        Write-Host "[WARN] PID=$pidNum 并非 bridge_daemon.py，已跳过强杀，仅清理过期 daemon.pid。" -ForegroundColor Yellow
    } else {
        Write-Host "[INFO] 进程 PID=$pidNum 已不存在。" -ForegroundColor Yellow
    }
}
Remove-Item $PidFile -Force -ErrorAction SilentlyContinue

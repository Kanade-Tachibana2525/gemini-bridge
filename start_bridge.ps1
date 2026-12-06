param(
    [string]$BusDir = "D:\gemini-bridge-bus",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$ToolsDir = $PSScriptRoot
$DaemonPy = Join-Path $ToolsDir "bridge_daemon.py"
$CtlPy = Join-Path $ToolsDir "bridge_ctl.py"
$PidFile = Join-Path $BusDir "daemon.pid"
$ConfigFile = Join-Path $BusDir "bridge_config.json"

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
        $resp = Invoke-WebRequest -Uri "$Endpoint/api/ping" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

if (-not (Test-Path $BusDir)) {
    New-Item -ItemType Directory -Path $BusDir -Force | Out-Null
}

$endpoint = Get-BridgeEndpoint

# Check if already running (verify both PID and /api/ping health)
if (Test-Path $PidFile) {
    $oldPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPid -and ($oldPid -match '^\d+$') -and (Get-Process -Id ([int]$oldPid) -ErrorAction SilentlyContinue)) {
        if (Test-BridgePing -Endpoint $endpoint) {
            Write-Host "[OK] Gemini Bridge v2 守护进程已在运行 (PID=$oldPid, $endpoint)" -ForegroundColor Green
            py -3 $CtlPy --bus $BusDir token
            exit 0
        }
        Write-Host "[WARN] 检测到旧 PID=$oldPid 存活但 /api/ping 无响应，尝试重新拉起..." -ForegroundColor Yellow
    }
}

if ($Foreground) {
    Write-Host "=== 启动 Gemini Bridge v2（前台模式，Ctrl+C 退出）===" -ForegroundColor Cyan
    py -3 $DaemonPy --bus $BusDir
    exit $LASTEXITCODE
}

$outLog = Join-Path $BusDir "logs\stdout.log"
$errLog = Join-Path $BusDir "logs\stderr.log"
New-Item -ItemType Directory -Path (Join-Path $BusDir "logs") -Force | Out-Null

$proc = Start-Process -FilePath "py" `
    -ArgumentList @("-3", $DaemonPy, "--bus", $BusDir) `
    -WindowStyle Hidden `
    -RedirectStandardOutput $outLog `
    -RedirectStandardError $errLog `
    -PassThru

$ready = $false
$deadline = [DateTime]::UtcNow.AddSeconds(6)
while ([DateTime]::UtcNow -lt $deadline) {
    $endpoint = Get-BridgeEndpoint
    if (Test-BridgePing -Endpoint $endpoint) {
        $ready = $true
        break
    }
    if ($proc.HasExited) {
        break
    }
    Start-Sleep -Milliseconds 250
}

if (-not $ready) {
    Write-Host "[ERROR] 守护进程启动失败或 6 秒内未响应 /api/ping，错误日志:" -ForegroundColor Red
    Get-Content $errLog -Tail 30 -ErrorAction SilentlyContinue
    exit 1
}

$realPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
if (-not $realPid) { $realPid = $proc.Id }

Write-Host "=== Gemini Bridge v2 自动桥接守护进程已后台启动 (PID=$realPid, $endpoint) ===" -ForegroundColor Green
py -3 $CtlPy --bus $BusDir token
Write-Host ""
Write-Host "提示：复制上面的 token 到 Edge/Chrome 扩展弹窗中配对一次即可。" -ForegroundColor Cyan
Write-Host "查看状态：py -3 `"$CtlPy`" status"
Write-Host "停止服务：powershell -File `"$ToolsDir\stop_bridge.ps1`""

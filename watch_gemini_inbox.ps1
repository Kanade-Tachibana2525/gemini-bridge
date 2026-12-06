param(
    [string]$InboxPath = "D:\gemini-bridge-bus\01-inbox_from_gemini"
)

if (-not (Test-Path $InboxPath)) {
    Write-Host "[ERROR] 未找到 v2 本机总线收件箱目录: $InboxPath" -ForegroundColor Red
    exit 1
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = [System.Drawing.SystemIcons]::Information
$notify.Visible = $true

$watcher = New-Object System.IO.FileSystemWatcher
$watcher.Path = $InboxPath
$watcher.Filter = "*.md"
$watcher.NotifyFilter = [System.IO.NotifyFilters]::FileName
$watcher.IncludeSubdirectories = $false
$watcher.EnableRaisingEvents = $true

$ctx = [hashtable]::Synchronized(@{
    Seen   = @{}
    Notify = $notify
})

Write-Host "=== Gemini Bridge v2 本机总线收件箱只读提醒已启动（零 Token）===" -ForegroundColor Cyan
Write-Host "监听本机总线目录: $InboxPath（按 Ctrl+C 停止）"

$action = {
    $state = $Event.MessageData
    $name = $Event.SourceEventArgs.Name
    $fullPath = $Event.SourceEventArgs.FullPath
    if ($name -match '^\.tmp' -or $name -match '^~' -or -not (Test-Path $fullPath -PathType Leaf)) {
        return
    }

    $now = [DateTime]::UtcNow
    if ($state.Seen.ContainsKey($name) -and ($now - $state.Seen[$name]).TotalSeconds -lt 5) {
        return
    }
    if ($state.Seen.Count -gt 200) { $state.Seen.Clear() }
    $state.Seen[$name] = $now

    $time = Get-Date -Format "HH:mm:ss"
    Write-Host "[$time] 本机总线收到新任务单: $name（若守护进程已运行将自动调度，也可在 AGY/DSH 输入「收信」手动接单）" -ForegroundColor Green
    $state.Notify.BalloonTipTitle = "Gemini Bridge v2 收到新任务单"
    $state.Notify.BalloonTipText = "本机总线任务单: $name`n守护进程将自动接单，或手动输入「收信」"
    $state.Notify.ShowBalloonTip(4000)
}

$created = Register-ObjectEvent $watcher "Created" -MessageData $ctx -Action $action
$renamed = Register-ObjectEvent $watcher "Renamed" -MessageData $ctx -Action $action

try {
    while ($true) { Start-Sleep -Seconds 1 }
} finally {
    Unregister-Event -SourceIdentifier $created.Name -ErrorAction SilentlyContinue
    Unregister-Event -SourceIdentifier $renamed.Name -ErrorAction SilentlyContinue
    $notify.Visible = $false
    $watcher.Dispose()
    $notify.Dispose()
}

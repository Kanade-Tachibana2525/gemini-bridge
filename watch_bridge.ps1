param(
    [string]$BusDir = "D:\gemini-bridge-bus",
    [int]$RefreshMs = 800,
    [switch]$Once
)

$ErrorActionPreference = "SilentlyContinue"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
try { $Host.UI.RawUI.WindowTitle = "Gemini Bridge v2 · 实时进度仪表盘" } catch {}

$DaemonLog = Join-Path $BusDir "logs\daemon.log"
$StateFile = Join-Path $BusDir "bridge_state.json"
$ConfigFile = Join-Path $BusDir "bridge_config.json"
$OutboxDir = Join-Path $BusDir "02-outbox_from_agy"

$ESC = [char]27
$RST = "$ESC[0m"
$BOLD = "$ESC[1m"
$DIM = "$ESC[2m"
$RED = "$ESC[91m"
$GRN = "$ESC[92m"
$YEL = "$ESC[93m"
$BLU = "$ESC[94m"
$MAG = "$ESC[95m"
$CYN = "$ESC[96m"
$WHT = "$ESC[97m"
$GRY = "$ESC[90m"
$CLR_EOL = "$ESC[K"
$CLR_EOS = "$ESC[J"

$SPINNER = @("|", "/", "-", "\")
$IGNORE_DIRS = @(".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", "dist", "build")

function Get-DisplayWidth {
    param([string]$Text)
    if ([string]::IsNullOrEmpty($Text)) { return 0 }
    $clean = [regex]::Replace($Text, "\x1b\[[0-9;]*[A-Za-z]", "")
    $w = 0
    foreach ($ch in $clean.ToCharArray()) {
        $code = [int]$ch
        if ($code -ge 0x1100 -and (
            ($code -le 0x115F) -or
            ($code -ge 0x2E80 -and $code -le 0xA4CF) -or
            ($code -ge 0xAC00 -and $code -le 0xD7A3) -or
            ($code -ge 0xF900 -and $code -le 0xFAFF) -or
            ($code -ge 0xFE10 -and $code -le 0xFE6F) -or
            ($code -ge 0xFF00 -and $code -le 0xFF60) -or
            ($code -ge 0xFFE0 -and $code -le 0xFFE6)
        )) {
            $w += 2
        } else {
            $w += 1
        }
    }
    return $w
}

function Limit-Text {
    param([string]$Text, [int]$MaxCols)
    if ([string]::IsNullOrEmpty($Text) -or $MaxCols -le 3) { return "" }
    $sb = [System.Text.StringBuilder]::new()
    $w = 0
    foreach ($ch in $Text.ToCharArray()) {
        $cw = if ([int]$ch -ge 0x1100 -and ([int]$ch -ge 0x2E80)) { 2 } else { 1 }
        if (($w + $cw) -gt ($MaxCols - 1)) {
            [void]$sb.Append("…")
            break
        }
        [void]$sb.Append($ch)
        $w += $cw
    }
    return $sb.ToString()
}

function Format-Bar {
    param(
        [double]$Current,
        [double]$Max,
        [int]$Width = 18,
        [string]$FillColor = $CYN
    )
    if ($Max -le 0) { $Max = 1 }
    $ratio = [Math]::Max(0.0, [Math]::Min(1.0, $Current / $Max))
    $filled = [int][Math]::Round($ratio * $Width)
    $empty = [Math]::Max(0, $Width - $filled)
    return "${FillColor}$([string]::new([char]0x2588, $filled))${GRY}$([string]::new([char]0x2591, $empty))${RST}"
}

function Format-Duration {
    param([double]$Seconds)
    if ($Seconds -lt 0) { $Seconds = 0 }
    $ts = [TimeSpan]::FromSeconds([int]$Seconds)
    if ($ts.TotalHours -ge 1) {
        return "{0:D2}:{1:D2}:{2:D2}" -f [int]$ts.TotalHours, $ts.Minutes, $ts.Seconds
    }
    return "{0:D2}:{1:D2}" -f $ts.Minutes, $ts.Seconds
}

function Load-Config {
    if (-not (Test-Path $ConfigFile)) { return $null }
    try {
        return Get-Content $ConfigFile -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        return $null
    }
}

function Fetch-LiveStatus {
    param($Cfg)
    $online = $false
    $st = $null
    if ($Cfg -and $Cfg.token) {
        $epHost = if ($Cfg.host) { $Cfg.host } else { "127.0.0.1" }
        $epPort = if ($Cfg.port) { $Cfg.port } else { 18765 }
        $url = "http://${epHost}:${epPort}/api/ctl/status"
        try {
            $req = [System.Net.HttpWebRequest]::Create($url)
            $req.Method = "GET"
            $req.Timeout = 700
            $req.ReadWriteTimeout = 700
            $req.Headers.Add("X-Bridge-Token", [string]$Cfg.token)
            $resp = $req.GetResponse()
            try {
                $sr = [System.IO.StreamReader]::new($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
                $body = $sr.ReadToEnd()
                $sr.Dispose()
                $st = $body | ConvertFrom-Json
                $online = $true
            } finally {
                $resp.Close()
            }
        } catch {
            $online = $false
        }
    }
    if (-not $st -and (Test-Path $StateFile)) {
        for ($i = 0; $i -lt 2; $i++) {
            try {
                $st = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
                break
            } catch {
                Start-Sleep -Milliseconds 40
            }
        }
    }
    return @{ Online = $online; State = $st }
}

function Get-PipelineIndex {
    param($St, [bool]$Online)
    if (-not $Online -or -not $St) { return 0 }
    $status = [string]$St.status
    $round = if ($null -ne $St.current_round) { [int]$St.current_round } else { 0 }
    $pending = if ($null -ne $St.pending_web_jobs) { [int]$St.pending_web_jobs } else { 0 }
    $inflight = if ($null -ne $St.inflight_web_jobs) { [int]$St.inflight_web_jobs } else { 0 }
    $inbox = if ($null -ne $St.inbox_count) { [int]$St.inbox_count } else { 0 }

    if ($status -eq "EXECUTING" -or $status -eq "READY_FOR_IDE") { return 4 }
    if ($status -eq "WAITING_WEB" -or $inflight -gt 0) {
        if ($round -gt 0) { return 5 }
        return 2
    }
    if ($pending -gt 0) { return 1 }
    if ($inbox -gt 0 -or $status -eq "PAUSED_HUMAN") { return 3 }
    if ($status -eq "IDLE" -and $St.last_completion -and $St.last_completion.kind -eq "done") { return 6 }
    return 0
}

function Render-Pipeline {
    param($St, [bool]$Online)
    $steps = @("1.发往云端", "2.云端规划", "3.安全审计", "4.本地执行", "5.云端复核", "6.验收收官")
    $idx = Get-PipelineIndex -St $St -Online $Online
    $isPaused = ($St -and ($St.status -eq "PAUSED_HUMAN" -or $St.status -eq "STOPPED" -or $St.paused))
    $parts = @()
    for ($i = 1; $i -le $steps.Count; $i++) {
        $label = $steps[$i - 1]
        if ($idx -eq 6) {
            $parts += "${GRN}[✓ $label]${RST}"
        } elseif ($i -lt $idx) {
            $parts += "${GRN}[✓ $label]${RST}"
        } elseif ($i -eq $idx) {
            if ($isPaused) {
                $parts += "${RED}${BOLD}[▲ $label]${RST}"
            } else {
                $parts += "${CYN}${BOLD}[● $label]${RST}"
            }
        } else {
            $parts += "${GRY}[○ $label]${RST}"
        }
    }
    return ($parts -join "${GRY}→${RST}")
}

function Scan-ModifiedFiles {
    param([string]$TargetDir, [double]$SinceEpoch)
    if ([string]::IsNullOrWhiteSpace($TargetDir) -or -not (Test-Path $TargetDir)) { return @() }
    $sinceDt = [DateTimeOffset]::FromUnixTimeSeconds([long][Math]::Max(0, $SinceEpoch - 2)).LocalDateTime
    $hits = [System.Collections.Generic.List[object]]::new()
    try {
        $rootLen = $TargetDir.TrimEnd('\', '/').Length
        $stack = [System.Collections.Generic.Stack[string]]::new()
        $stack.Push($TargetDir)
        $scanned = 0
        while ($stack.Count -gt 0 -and $scanned -lt 1500) {
            $cur = $stack.Pop()
            foreach ($f in [System.IO.Directory]::EnumerateFiles($cur)) {
                $scanned++
                $fi = [System.IO.FileInfo]::new($f)
                if ($fi.LastWriteTime -ge $sinceDt) {
                    $rel = if ($f.Length -gt $rootLen + 1) { $f.Substring($rootLen + 1) } else { $fi.Name }
                    $hits.Add([pscustomobject]@{
                        Rel = $rel
                        Time = $fi.LastWriteTime
                        SizeKB = [Math]::Round($fi.Length / 1024.0, 1)
                    })
                }
            }
            foreach ($d in [System.IO.Directory]::EnumerateDirectories($cur)) {
                $dn = [System.IO.Path]::GetFileName($d)
                if ($IGNORE_DIRS -notcontains $dn) {
                    $stack.Push($d)
                }
            }
        }
    } catch {}
    return @($hits | Sort-Object Time -Descending | Select-Object -First 5)
}

function Get-WorkerStats {
    param($ExecTask)
    $proc = $null
    if ($ExecTask -and $ExecTask.pid) {
        $proc = Get-Process -Id ([int]$ExecTask.pid) -ErrorAction SilentlyContinue
    }
    if (-not $proc) {
        $proc = Get-Process -Name "agy" -ErrorAction SilentlyContinue | Sort-Object StartTime -Descending | Select-Object -First 1
    }
    if (-not $proc) { return $null }
    return @{
        Id = $proc.Id
        CpuSec = [Math]::Round($proc.CPU, 1)
        MemMB = [Math]::Round($proc.WorkingSet64 / 1MB, 0)
    }
}

# Incremental log reader state
if (-not (Test-Path $DaemonLog)) {
    New-Item -ItemType Directory -Path (Split-Path $DaemonLog) -Force | Out-Null
    New-Item -ItemType File -Path $DaemonLog -Force | Out-Null
}
[long]$lastOffset = 0
$logInit = $false
$pendingTail = ""
$logRing = [System.Collections.Generic.List[string]]::new()
$fileShare = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete

function Read-NewLogLines {
    if (-not (Test-Path $DaemonLog)) { return }
    $fs = $null
    try {
        $fs = [System.IO.FileStream]::new($DaemonLog, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $fileShare)
        $len = $fs.Length
        if (-not $script:logInit) {
            $startPos = [Math]::Max([long]0, $len - 8192)
            [void]$fs.Seek($startPos, [System.IO.SeekOrigin]::Begin)
            $toRead = [int]($len - $startPos)
            if ($toRead -gt 0) {
                $buf = New-Object byte[] $toRead
                $n = $fs.Read($buf, 0, $toRead)
                $chunk = [System.Text.Encoding]::UTF8.GetString($buf, 0, $n)
                $lines = $chunk -split "`r?`n"
                if ($startPos -gt 0 -and $lines.Count -gt 1) {
                    $lines = $lines[1..($lines.Count - 1)]
                }
                foreach ($ln in $lines) {
                    if ($ln -ne "") { $script:logRing.Add($ln) }
                }
            }
            $script:lastOffset = $fs.Position
            $script:logInit = $true
        } else {
            if ($len -lt $script:lastOffset) {
                $script:lastOffset = 0
                $script:pendingTail = ""
            }
            if ($len -gt $script:lastOffset) {
                [void]$fs.Seek($script:lastOffset, [System.IO.SeekOrigin]::Begin)
                $toRead = [int]($len - $script:lastOffset)
                $buf = New-Object byte[] $toRead
                $n = $fs.Read($buf, 0, $toRead)
                if ($n -gt 0) {
                    $script:lastOffset += $n
                    $text = $script:pendingTail + [System.Text.Encoding]::UTF8.GetString($buf, 0, $n)
                    $parts = $text -split "`r?`n", -1
                    if ($text.EndsWith("`n")) {
                        $script:pendingTail = ""
                        $complete = $parts[0..($parts.Count - 2)]
                    } else {
                        $script:pendingTail = $parts[$parts.Count - 1]
                        $complete = if ($parts.Count -gt 1) { $parts[0..($parts.Count - 2)] } else { @() }
                    }
                    foreach ($ln in $complete) {
                        if ($ln -ne "") { $script:logRing.Add($ln) }
                    }
                }
            }
        }
        while ($script:logRing.Count -gt 40) {
            $script:logRing.RemoveAt(0)
        }
    } catch {
    } finally {
        if ($null -ne $fs) { $fs.Dispose() }
    }
}

$cfg = Load-Config
$tick = 0
$lastModScanTick = -10
$cachedModFiles = @()
$lastWinW = 0
$lastWinH = 0

try { if (-not $Once) { Clear-Host } } catch {}
if (-not $Once) {
    try { [Console]::Write("$ESC[?25l") } catch {}
}

try {
    while ($true) {
        try {
            if (-not $Once) {
                try {
                    if ([Console]::KeyAvailable) {
                        $key = [Console]::ReadKey($true)
                        if ($key.KeyChar -eq 'q' -or $key.KeyChar -eq 'Q') { break }
                        if ($key.KeyChar -eq 'r' -or $key.KeyChar -eq 'R') { Clear-Host }
                    }
                } catch {}
            }

            if ($tick % 10 -eq 0) { $cfg = Load-Config }
            $live = Fetch-LiveStatus -Cfg $cfg
            $online = [bool]$live.Online
            $st = $live.State
            Read-NewLogLines

            $winW = 104
            $winH = 30
            try {
                $cw = [Console]::WindowWidth
                $ch = [Console]::WindowHeight
                if ($cw -ge 60) { $winW = $cw }
                if ($ch -ge 16) { $winH = $ch }
            } catch {}
            if (-not $Once -and ($winW -ne $lastWinW -or $winH -ne $lastWinH)) {
                try { Clear-Host } catch {}
                $lastWinW = $winW
                $lastWinH = $winH
            }

        $sep = [string]::new([char]0x2500, [Math]::Min($winW - 1, 118))
        $spin = $SPINNER[$tick % $SPINNER.Count]
        $nowStr = (Get-Date).ToString("HH:mm:ss")

        $statusRaw = if (-not $online) { "OFFLINE" } elseif ($st) { [string]$st.status } else { "UNKNOWN" }
        $mode = if ($st -and $st.agy_dispatch_mode) { ([string]$st.agy_dispatch_mode).ToUpper() } elseif ($cfg -and $cfg.agy_dispatch_mode) { ([string]$cfg.agy_dispatch_mode).ToUpper() } else { "CLI" }
        $badge = switch ($statusRaw) {
            "EXECUTING"     { "${CYN}${BOLD} $spin 本地执行中 (EXECUTING) ${RST}" }
            "READY_FOR_IDE" { "${CYN}${BOLD} $spin 待 IDE 窗口领单 (READY_FOR_IDE) ${RST}" }
            "WAITING_WEB"   { "${MAG}${BOLD} $spin 云端思考中 (WAITING_WEB) ${RST}" }
            "PAUSED_HUMAN"  { "${RED}${BOLD} ▲ 待人工拍板 (PAUSED) ${RST}" }
            "STOPPED"       { "${RED}${BOLD} ■ 已急停 (STOPPED) ${RST}" }
            "IDLE"          { "${GRN}${BOLD} ● 空闲待命 (IDLE) ${RST}" }
            default         { "${RED}${BOLD} ○ 守护离线 (OFFLINE) ${RST}" }
        }

        $sb = [System.Text.StringBuilder]::new(4096)
        [void]$sb.Append("$ESC[H")
        $linesUsed = 0
        $addLine = {
            param([string]$Line)
            [void]$sb.Append($Line).Append($CLR_EOL).Append("`n")
            $script:linesUsed++
        }

        # 1. Header
        & $addLine "${CYN}${BOLD} Gemini Bridge v2 · 实时进度仪表盘${RST}  ${badge}  ${GRY}| AGY:${WHT}${mode}${GRY} | ${nowStr} | [Q]退出 [R]重绘${RST}"
        & $addLine "${GRY}${sep}${RST}"

        # 2. Pipeline
        $pipeLine = Render-Pipeline -St $st -Online $online
        & $addLine " 流水线: $pipeLine"
        & $addLine "${GRY}${sep}${RST}"

        # 3. Active work card
        $nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        if ($statusRaw -eq "EXECUTING") {
            $et = $st.executing_task
            $tid = if ($et -and $et.task_id) { $et.task_id } else { $st.last_task_id }
            $slug = if ($et -and $et.slug) { " · $($et.slug)" } else { "" }
            $execEnd = if ($et -and $et.executor) { ([string]$et.executor).ToUpper() } else { "AGY" }
            $tdir = if ($et -and $et.target_dir) { [string]$et.target_dir } else { [string]$st.last_target_dir }
            $elapsed = if ($et -and $et.started_ts) { Format-Duration ($nowEpoch - [double]$et.started_ts) } else { "--:--" }
            $wstat = Get-WorkerStats -ExecTask $et
            $procInfo = if ($wstat) { "${GRN}PID $($wstat.Id)${RST} · CPU ${WHT}$($wstat.CpuSec)s${RST} · RAM ${WHT}$($wstat.MemMB)MB${RST}" } else { "${YEL}子进程启动中…${RST}" }
            & $addLine (" ${CYN}${BOLD}▶ 当前作业${RST}  {0}  ${GRY}| 执行端:${RST} ${WHT}{1}({2})${RST}  ${GRY}| 已耗时:${RST} ${YEL}${BOLD}{3}${RST}" -f (Limit-Text "$tid$slug" 42), $execEnd, $mode, $elapsed)
            & $addLine (" ${GRY}  目标目录:${RST} {0}  ${GRY}| 活性:${RST} {1}" -f (Limit-Text $tdir 48), $procInfo)
        } elseif ($statusRaw -eq "READY_FOR_IDE") {
            $pt = $st.ide_pending_task
            $tid = if ($pt -and $pt.task_id) { $pt.task_id } else { $st.last_task_id }
            $slug = if ($pt -and $pt.slug) { " · $($pt.slug)" } else { "" }
            $tdir = if ($pt -and $pt.target_dir) { [string]$pt.target_dir } else { [string]$st.last_target_dir }
            $elapsed = if ($pt -and $pt.ready_ts) { Format-Duration ($nowEpoch - [double]$pt.ready_ts) } else { "--:--" }
            & $addLine (" ${CYN}${BOLD}▶ 待 IDE 领单${RST}  {0}  ${GRY}| 已就绪:${RST} ${YEL}${BOLD}{1}${RST}" -f (Limit-Text "$tid$slug" 46), $elapsed)
            & $addLine (" ${GRY}  目标目录:${RST} {0}  ${GRY}| 提示: 当前 IDE 窗口 wait-event 将自动唤醒执行${RST}" -f (Limit-Text $tdir 44))
        } elseif ($statusRaw -eq "WAITING_WEB") {
            $aj = $st.active_job
            $jid = if ($aj -and $aj.job_id) { $aj.job_id } else { "-" }
            $jsrc = if ($aj -and $aj.source) { $aj.source } else { "-" }
            $elapsed = if ($aj -and $aj.dispatched_ts) { Format-Duration ($nowEpoch - [double]$aj.dispatched_ts) } else { "--:--" }
            $tabTitle = if ($st.bound_tab -and $st.bound_tab.title) { $st.bound_tab.title } else { "Google Gemini" }
            & $addLine (" ${MAG}${BOLD}▶ 等待云端${RST}  作业 ${WHT}{0}${RST} (${GRY}{1}${RST})  ${GRY}| 已等待:${RST} ${YEL}${BOLD}{2}${RST}" -f $jid, (Limit-Text $jsrc 24), $elapsed)
            & $addLine (" ${GRY}  绑定页面:${RST} ${WHT}{0}${RST}" -f (Limit-Text $tabTitle ($winW - 14)))
        } elseif ($statusRaw -eq "PAUSED_HUMAN" -or $statusRaw -eq "STOPPED") {
            $reason = if ($st.pause_reason) { [string]$st.pause_reason } else { "等待人工介入" }
            & $addLine (" ${RED}${BOLD}▶ 暂停原因:${RST} ${YEL}{0}${RST}" -f (Limit-Text $reason ($winW - 15)))
            if ($st.pending_approval -and $st.pending_approval.task_id) {
                & $addLine (" ${GRY}  待审批单:${RST} ${WHT}{0}${RST}  ${GRY}→ 在扩展点「放行/驳回」或运行 bridge_ctl approve/reject${RST}" -f $st.pending_approval.task_id)
            } else {
                & $addLine " ${GRY}  操作提示: 处理完毕后在扩展点「恢复」或运行 bridge_ctl resume${RST}"
            }
        } else {
            $comp = if ($st) { $st.last_completion } else { $null }
            if ($comp -and $comp.summary) {
                $oneLine = ([string]$comp.summary) -replace "\r?\n", " "
                & $addLine (" ${GRN}${BOLD}▶ 最近完成${RST}  ${GRY}({0})${RST} {1}" -f $comp.ts, (Limit-Text $oneLine ($winW - 35)))
            } else {
                & $addLine " ${GRY}▶ 当前无运行中任务，可直接通过 /gemini-bridge <需求> 派发新任务。${RST}"
            }
            $lastTid = if ($st -and $st.last_task_id) { $st.last_task_id } else { "-" }
            $lastSec = if ($st -and $null -ne $st.last_exec_seconds) { "$($st.last_exec_seconds)s" } else { "-" }
            & $addLine (" ${GRY}  最近任务:${RST} ${WHT}{0}${RST}  ${GRY}| 上轮耗时:${RST} ${WHT}{1}${RST}" -f $lastTid, $lastSec)
        }

        # 4. Meters & queues
        $curRound = if ($st -and $null -ne $st.current_round) { [int]$st.current_round } else { 0 }
        $maxRound = if ($st -and $st.max_rounds) { [int]$st.max_rounds } else { 5 }
        $sTurns = if ($st -and $null -ne $st.session_turns) { [int]$st.session_turns } else { 0 }
        $maxTurns = if ($st -and $st.max_session_turns) { [int]$st.max_session_turns } else { 12 }
        $tok = if ($st -and $null -ne $st.session_est_tokens) { [int]$st.session_est_tokens } else { 0 }
        $maxTok = if ($st -and $st.max_session_tokens) { [int]$st.max_session_tokens } else { 400000 }
        $tokK = [Math]::Round($tok / 1000.0, 1)
        $maxTokK = [Math]::Round($maxTok / 1000.0, 0)
        $tokPct = if ($maxTok -gt 0) { [int][Math]::Round(($tok * 100.0) / $maxTok) } else { 0 }
        $tokColor = if ($tokPct -ge 75) { $RED } elseif ($tokPct -ge 50) { $YEL } else { $GRN }

        $roundBar = Format-Bar -Current $curRound -Max $maxRound -Width 10 -FillColor $CYN
        $ctxBar = Format-Bar -Current $tok -Max $maxTok -Width 16 -FillColor $tokColor
        $cacheStr = if ($st -and $null -ne $st.last_cache_pct) { "${GRN}$($st.last_cache_pct)%${RST}" } else { "${GRY}-${RST}" }
        $qPending = if ($st -and $null -ne $st.pending_web_jobs) { [int]$st.pending_web_jobs } else { 0 }
        $qInflight = if ($st -and $null -ne $st.inflight_web_jobs) { [int]$st.inflight_web_jobs } else { 0 }
        $qInbox = if ($st -and $null -ne $st.inbox_count) { [int]$st.inbox_count } else { 0 }

        $tabStr = "${RED}未绑定${RST}"
        if ($st -and $st.bound_tab -and $st.bound_tab.tabId) {
            $ageTxt = ""
            try {
                $seenDt = [DateTime]::Parse([string]$st.bound_tab.lastSeen)
                $ageSec = [int][Math]::Max(0, ((Get-Date) - $seenDt).TotalSeconds)
                $ageTxt = "${ageSec}s前"
            } catch {}
            $tabStr = "${GRN}$($st.bound_tab.browser)#$($st.bound_tab.tabId)${RST} ${GRY}($ageTxt)${RST}"
        }

        $cacheOrIde = if ($mode -eq "IDE" -and $st) {
            $it = if ($null -ne $st.ide_window_turns) { [int]$st.ide_window_turns } else { 0 }
            $mit = if ($st.max_ide_window_turns) { [int]$st.max_ide_window_turns } else { 6 }
            $itok = if ($null -ne $st.ide_est_tokens) { [Math]::Round([double]$st.ide_est_tokens / 1000.0, 0) } else { 0 }
            $mitok = if ($st.ide_max_context_tokens) { [Math]::Round([double]$st.ide_max_context_tokens / 1000.0, 0) } else { 180 }
            "IDE窗: ${CYN}${it}/${mit}轮 · ~${itok}k/${mitok}k${RST}"
        } else {
            "KV缓存命中: $cacheStr"
        }

        & $addLine "${GRY}${sep}${RST}"
        & $addLine (" 轮次: {0} {1}/{2}   上下文: {3} {4}/{5}轮 · ~{6}k/{7}k tok ({8}%)" -f $roundBar, $curRound, $maxRound, $ctxBar, $sTurns, $maxTurns, $tokK, $maxTokK, $tokPct)
        & $addLine (" 队列: 待发 ${WHT}{0}${RST} / 在途 ${WHT}{1}${RST} / 收件箱 ${WHT}{2}${RST}   {3}   绑定页: {4}" -f $qPending, $qInflight, $qInbox, $cacheOrIde, $tabStr)
        & $addLine "${GRY}${sep}${RST}"

        # 5. Live file radar (during EXECUTING) or recent receipts (when IDLE/WAITING)
        if ($statusRaw -eq "EXECUTING") {
            $et = $st.executing_task
            $tdir = if ($et -and $et.target_dir) { [string]$et.target_dir } else { [string]$st.last_target_dir }
            $sinceTs = if ($et -and $et.started_ts) { [double]$et.started_ts } else { $nowEpoch - 120 }
            if (($tick - $lastModScanTick) -ge 3) {
                $cachedModFiles = Scan-ModifiedFiles -TargetDir $tdir -SinceEpoch $sinceTs
                $lastModScanTick = $tick
            }
            & $addLine " ${BOLD}${WHT}实时文件改动雷达${RST} ${GRY}(本轮开始后已落盘的最新改动):${RST}"
            if ($cachedModFiles.Count -gt 0) {
                foreach ($mf in $cachedModFiles) {
                    $tStr = $mf.Time.ToString("HH:mm:ss")
                    & $addLine ("   ${GRN}✎${RST} {0}  ${GRY}[{1} · {2} KB]${RST}" -f (Limit-Text $mf.Rel ($winW - 26)), $tStr, $mf.SizeKB)
                }
            } else {
                & $addLine "   ${GRY}(正在阅读代码/分析方案，尚未写入文件…)${RST}"
            }
        } else {
            $cachedModFiles = @()
            & $addLine " ${BOLD}${WHT}最近执行回执${RST} ${GRY}(02-outbox_from_agy):${RST}"
            $recs = @(Get-ChildItem $OutboxDir -Filter "*-receipt.md" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 3)
            if ($recs.Count -gt 0) {
                foreach ($rc in $recs) {
                    $tStr = $rc.LastWriteTime.ToString("MM-dd HH:mm:ss")
                    $kb = [Math]::Round($rc.Length / 1024.0, 1)
                    & $addLine ("   ${CYN}•${RST} {0}  ${GRY}[{1} · {2} KB]${RST}" -f (Limit-Text $rc.Name ($winW - 28)), $tStr, $kb)
                }
            } else {
                & $addLine "   ${GRY}(暂无历史回执)${RST}"
            }
        }

        # 6. Event timeline (fills remaining height cleanly, zero duplicate banner spam)
        & $addLine "${GRY}${sep}${RST}"
        & $addLine " ${BOLD}${WHT}实时事件流${RST} ${GRY}(logs\daemon.log):${RST}"
        $availLogLines = [Math]::Max(3, $winH - $linesUsed - 1)
        $totalLogs = $logRing.Count
        $startIdx = [Math]::Max(0, $totalLogs - $availLogLines)
        for ($i = $startIdx; $i -lt $totalLogs; $i++) {
            $rawLn = Limit-Text $logRing[$i] ($winW - 2)
            $colored = if ($rawLn -match '\[ERROR\]') { "${RED}$rawLn${RST}" }
                       elseif ($rawLn -match '\[WARN\]') { "${YEL}$rawLn${RST}" }
                       elseif ($rawLn -match 'finished via|succeeded|DONE') { "${GRN}$rawLn${RST}" }
                       else { "${WHT}$rawLn${RST}" }
            & $addLine " $colored"
        }

            [void]$sb.Append($CLR_EOS)
            [Console]::Write($sb.ToString())
        } catch {
            Write-Host "[TUI RENDER WARN] $($_.Exception.Message)" -ForegroundColor Yellow
        }

        if ($Once) { break }
        $tick++
        Start-Sleep -Milliseconds $RefreshMs
    }
} finally {
    if (-not $Once) {
        try { [Console]::Write("$ESC[?25h$RST`n") } catch {}
    }
}

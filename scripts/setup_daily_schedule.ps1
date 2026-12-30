# Windows PowerShell 5.1 compatible daily task scheduler for Social Growth (DRAFT_ONLY)
# Supports randomized time windows:
#   - Mode="daily_window"    : run once per day at a random time inside [WindowStart, WindowEnd]
#   - Mode="active_interval" : repeat every IntervalHours inside [WindowStart, WindowEnd] with RandomDelayMinutes jitter (night silent)
# Supported PublishedDateFilter values: recent2d | yesterday | today | all | YYYY-MM-DD
param(
    [ValidateSet("install", "status", "run-now", "remove")]
    [string]$Action = "status",
    [ValidateSet("daily_window", "active_interval")]
    [string]$Mode = "daily_window",
    [string]$Time = "10:00",
    [string]$WindowStart = "",
    [string]$WindowEnd = "11:30",
    [int]$IntervalHours = 2,
    [int]$RandomDelayMinutes = -1,
    [string]$Project = "petenna",
    [int]$MaxArticles = 0,
    [string]$PublishedDateFilter = "recent2d",
    [string]$Platforms = "douyin,channels",
    [string]$VideoMode = "story_broll",
    [string]$TaskName = "SocialGrowthDailyAutoDraft",
    [switch]$SkipWindowCheck
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ScriptPath = Join-Path $PSScriptRoot "setup_daily_schedule.ps1"

function Load-DotEnvFile {
    param([string]$EnvFilePath)
    if (-not (Test-Path $EnvFilePath)) {
        return
    }
    foreach ($line in Get-Content -Path $EnvFilePath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) {
            continue
        }
        $idx = $trimmed.IndexOf("=")
        if ($idx -le 0) {
            continue
        }
        $key = $trimmed.Substring(0, $idx).Trim()
        $val = $trimmed.Substring($idx + 1).Trim().Trim('"').Trim("'")
        if ($key) {
            [System.Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
}

function Convert-HHMMToMinutes {
    param([string]$Text, [int]$FallbackMinutes)
    if ($Text -match '^([01]?\d|2[0-3]):([0-5]\d)$') {
        return ([int]$Matches[1] * 60) + [int]$Matches[2]
    }
    return $FallbackMinutes
}

function Format-MinutesToHHMM {
    param([int]$TotalMinutes)
    $clamped = [Math]::Max(0, [Math]::Min(1439, $TotalMinutes))
    $hh = [Math]::Floor($clamped / 60)
    $mm = $clamped % 60
    return ("{0:00}:{1:00}" -f $hh, $mm)
}

$effectiveStartRaw = if ([string]::IsNullOrWhiteSpace($WindowStart)) { $Time } else { $WindowStart }
$startMin = Convert-HHMMToMinutes -Text $effectiveStartRaw -FallbackMinutes 570
$endMin = Convert-HHMMToMinutes -Text $WindowEnd -FallbackMinutes ($startMin + 120)
if ($endMin -le $startMin) {
    $endMin = [Math]::Min(1439, $startMin + 60)
}
$effectiveStart = Format-MinutesToHHMM -TotalMinutes $startMin
$effectiveEnd = Format-MinutesToHHMM -TotalMinutes $endMin
$spanMinutes = [Math]::Max(1, $endMin - $startMin)

if ($Action -eq "install") {
    $runnerDir = Join-Path $RepoRoot "data"
    if (-not (Test-Path $runnerDir)) {
        New-Item -ItemType Directory -Path $runnerDir -Force | Out-Null
    }
    $runnerPath = Join-Path $runnerDir "scheduled_task_runner.ps1"
    $runnerContent = "& `"$ScriptPath`" -Action run-now -Mode `"$Mode`" -WindowStart `"$effectiveStart`" -WindowEnd `"$effectiveEnd`" -Project `"$Project`" -MaxArticles $MaxArticles -PublishedDateFilter `"$PublishedDateFilter`" -Platforms `"$Platforms`" -VideoMode `"$VideoMode`"`r`nexit `$LASTEXITCODE`r`n"
    Set-Content -Path $runnerPath -Value $runnerContent -Encoding UTF8
    $fullCmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$ScriptPath`" -Action run-now -Mode `"$Mode`" -WindowStart `"$effectiveStart`" -WindowEnd `"$effectiveEnd`" -Project `"$Project`" -MaxArticles $MaxArticles -PublishedDateFilter `"$PublishedDateFilter`" -Platforms `"$Platforms`" -VideoMode `"$VideoMode`""
    $taskArgs = "-NoP -EP Bypass -WindowStyle Hidden -File `"$runnerPath`""
    $taskCmd = if ($fullCmd.Length -gt 250) { "powershell -NoP -EP Bypass -File `"$runnerPath`"" } else { $fullCmd }

    $effectiveDelay = 0
    if ($Mode -eq "daily_window") {
        if ($RandomDelayMinutes -ge 0) {
            $effectiveDelay = [Math]::Min(720, $RandomDelayMinutes)
        }
        else {
            $effectiveDelay = [Math]::Min(720, $spanMinutes)
        }
    }
    else {
        if ($RandomDelayMinutes -ge 0) {
            $effectiveDelay = [Math]::Min(180, $RandomDelayMinutes)
        }
        else {
            $effectiveDelay = 45
        }
    }

    $registeredViaCim = $false
    try {
        $taskAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArgs -WorkingDirectory $RepoRoot
        if ($Mode -eq "daily_window") {
            if ($effectiveDelay -gt 0) {
                $trigger = New-ScheduledTaskTrigger -Daily -At $effectiveStart -RandomDelay (New-TimeSpan -Minutes $effectiveDelay)
            }
            else {
                $trigger = New-ScheduledTaskTrigger -Daily -At $effectiveStart
            }
            Write-Host "[SG-111] Registering daily randomized-window Windows Scheduled Task '$TaskName' ($effectiveStart ~ $effectiveEnd, RandomDelay=${effectiveDelay}m, Platforms=$Platforms, DRAFT_ONLY)..."
        }
        else {
            $safeInterval = [Math]::Max(1, [Math]::Min(12, $IntervalHours))
            if ($effectiveDelay -gt 0) {
                $trigger = New-ScheduledTaskTrigger -Daily -At $effectiveStart -RandomDelay (New-TimeSpan -Minutes $effectiveDelay)
            }
            else {
                $trigger = New-ScheduledTaskTrigger -Daily -At $effectiveStart
            }
            $repTemplate = New-ScheduledTaskTrigger -Once -At $effectiveStart -RepetitionInterval (New-TimeSpan -Hours $safeInterval) -RepetitionDuration (New-TimeSpan -Minutes $spanMinutes)
            $trigger.Repetition = $repTemplate.Repetition
            Write-Host "[SG-111] Registering active-interval Windows Scheduled Task '$TaskName' ($effectiveStart ~ $effectiveEnd every ${safeInterval}h, RandomDelay=${effectiveDelay}m, Platforms=$Platforms, DRAFT_ONLY)..."
        }

        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2) -MultipleInstances IgnoreNew
        Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Settings $settings -Description "Social Growth auto rewrite and draft-box pipeline (DRAFT_ONLY, randomized time window)" -Force | Out-Null
        $registeredViaCim = $true
    }
    catch {
        Write-Warning "[SG-111] Register-ScheduledTask unavailable ($($_.Exception.Message)); falling back to schtasks..."
    }

    if (-not $registeredViaCim) {
        if ($Mode -eq "active_interval" -and $IntervalHours -gt 0) {
            $safeInterval = [Math]::Max(1, [Math]::Min(12, $IntervalHours))
            schtasks /Create /SC HOURLY /MO $safeInterval /ST $effectiveStart /TN $TaskName /F /TR $taskCmd
        }
        else {
            schtasks /Create /SC DAILY /ST $effectiveStart /TN $TaskName /F /TR $taskCmd
        }
        exit $LASTEXITCODE
    }
    exit 0
}

if ($Action -eq "status") {
    Write-Host "[SG-111] Querying Windows Scheduled Task '$TaskName'..."
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
        $trig = $t.Triggers | Select-Object -First 1
        Write-Host ("TaskName      : {0}" -f $t.TaskName)
        Write-Host ("State         : {0}" -f $t.State)
        Write-Host ("NextRunTime   : {0}" -f $info.NextRunTime)
        Write-Host ("LastRunTime   : {0}" -f $info.LastRunTime)
        if ($trig) {
            Write-Host ("StartBoundary : {0}" -f $trig.StartBoundary)
            Write-Host ("RandomDelay   : {0}" -f $trig.RandomDelay)
            if ($trig.Repetition) {
                Write-Host ("Repetition    : Interval={0} Duration={1}" -f $trig.Repetition.Interval, $trig.Repetition.Duration)
            }
        }
        exit 0
    }
    schtasks /Query /TN $TaskName /FO LIST
    exit $LASTEXITCODE
}

if ($Action -eq "remove") {
    Write-Host "[SG-111] Removing Windows Scheduled Task '$TaskName'..."
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        exit 0
    }
    schtasks /Delete /TN $TaskName /F
    exit $LASTEXITCODE
}

if ($Action -eq "run-now") {
    $envPath = Join-Path $RepoRoot ".env"
    Load-DotEnvFile -EnvFilePath $envPath
    Set-Location $RepoRoot
    $pyArgs = @(
        "scripts/run_daily_rewrite_and_draft.py",
        "--project", $Project,
        "--published-date-filter", $PublishedDateFilter,
        "--max-articles", "$MaxArticles",
        "--platforms", $Platforms,
        "--video-mode", $VideoMode,
        "--push-draft-box",
        "--notify-wecom"
    )
    if ($SkipWindowCheck) {
        $pyArgs += @("--skip-window-check", "--jitter-min-seconds", "0", "--jitter-max-seconds", "0")
    }
    elseif ($Mode -eq "active_interval") {
        $pyArgs += @("--active-window-start", $effectiveStart, "--active-window-end", $effectiveEnd, "--jitter-min-seconds", "30", "--jitter-max-seconds", "180")
    }
    else {
        $pyArgs += @("--jitter-min-seconds", "15", "--jitter-max-seconds", "90")
    }
    Write-Host "[SG-111] Running daily auto rewrite + draft-box pipeline (Mode=$Mode, Window=$effectiveStart~$effectiveEnd, Project=$Project, Filter=$PublishedDateFilter, Platforms=$Platforms, VideoMode=$VideoMode, MaxArticles=$MaxArticles, SkipWindowCheck=$SkipWindowCheck, DRAFT_ONLY=True)..."
    & py -3 @pyArgs
    exit $LASTEXITCODE
}

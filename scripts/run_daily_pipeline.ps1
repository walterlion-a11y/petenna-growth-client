# Windows PowerShell 5.1 daily draft generation + local draft-box push pipeline (DRAFT ONLY)
param(
    [string]$Topics = "",
    [string]$Platforms = "all",
    [switch]$DryRun,
    [switch]$SkipPush,
    [switch]$NotifyWecom,
    [switch]$KeepOpen
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    # 1. Soft switch check (config\enabled)
    $FlagFile = Join-Path $RepoRoot "config\enabled"
    if (Test-Path $FlagFile) {
        $FlagVal = (Get-Content $FlagFile -Raw).Trim()
        if ($FlagVal -ne "1") {
            Write-Host "[SG-07] Soft switch is paused (config\enabled=$FlagVal). Exiting safely."
            exit 0
        }
    }

    # 2. Load .env into current process environment without printing secrets
    $EnvFile = Join-Path $RepoRoot ".env"
    if (Test-Path $EnvFile) {
        foreach ($RawLine in Get-Content $EnvFile) {
            $Line = $RawLine.Trim()
            if (-not $Line -or $Line.StartsWith("#")) { continue }
            if ($Line -match "^([A-Za-z_][A-Za-z0-9_]*)=(.*)$") {
                $Key = $Matches[1]
                $Val = $Matches[2].Trim()
                if (($Val.StartsWith('"') -and $Val.EndsWith('"')) -or ($Val.StartsWith("'") -and $Val.EndsWith("'"))) {
                    $Val = $Val.Substring(1, $Val.Length - 2)
                }
                [Environment]::SetEnvironmentVariable($Key, $Val, "Process")
            }
        }
    }

    # 3. Resolve topics file
    if (-not $Topics) {
        $PreferredTopics = Join-Path $RepoRoot "drafts\petenna_topics.json"
        if (Test-Path $PreferredTopics) {
            $Topics = $PreferredTopics
        } else {
            $Topics = Join-Path $RepoRoot "content\topics.example.json"
        }
    }

    # 4. Run SG-06 daily draft generator
    $GenArgs = @("-3", "scripts/generate_daily_drafts.py", "--topics", $Topics)
    if ($DryRun) {
        $GenArgs += "--dry-run"
        $GenArgs += "--no-png"
    }
    if ($NotifyWecom -and -not $DryRun) {
        $GenArgs += "--notify-wecom"
    }

    Write-Host "[SG-07] Running daily draft generator..."
    $GenOutput = & py @GenArgs
    $GenExit = $LASTEXITCODE
    foreach ($OutLine in $GenOutput) {
        Write-Host $OutLine
    }
    if ($GenExit -ne 0) {
        Write-Error "[SG-07] generate_daily_drafts.py failed with exit code $GenExit"
        exit $GenExit
    }

    $BundleDir = ""
    foreach ($OutLine in $GenOutput) {
        if ($OutLine -match "Generated draft bundle:\s*(.+?)\s*\(warnings=") {
            $BundleDir = $Matches[1].Trim()
            break
        }
    }
    if (-not $BundleDir) {
        Write-Error "[SG-07] Could not parse generated draft bundle directory from generator output."
        exit 1
    }

    if ($SkipPush) {
        Write-Host "[SG-07] -SkipPush specified. Draft bundle ready at: $BundleDir"
        exit 0
    }

    # 5. Run SG-07 local draft-box pusher (DRAFT ONLY)
    $PushArgs = @("-3", "scripts/push_to_draft_box.py", "--draft-dir", $BundleDir, "--platforms", $Platforms)
    if ($DryRun) {
        $PushArgs += "--dry-run"
    }
    if ($NotifyWecom -and -not $DryRun) {
        $PushArgs += "--notify-wecom"
    }
    if ($KeepOpen) {
        $PushArgs += "--keep-open"
    }

    Write-Host "[SG-07] Pushing draft bundle to draft box (DRAFT ONLY)..."
    & py @PushArgs
    $PushExit = $LASTEXITCODE
    exit $PushExit
}
finally {
    Pop-Location
}

# Windows PowerShell 5.1 launcher for Social Growth local Web Console (loopback-only)
param(
    [int]$Port = 8787
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    # Silently load .env into current process environment without printing secrets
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

    # Idempotent guard: exit cleanly if the local console is already listening on $Port
    $alreadyUp = $false
    try {
        $probe = New-Object System.Net.Sockets.TcpClient
        $ar = $probe.BeginConnect("127.0.0.1", $Port, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(250, $false)) {
            $probe.EndConnect($ar)
            $alreadyUp = $true
        }
        $probe.Close()
    }
    catch {
        $alreadyUp = $false
    }
    if ($alreadyUp) {
        Write-Host "[SG-16] Local Web Console is already running on http://127.0.0.1:$Port"
        exit 0
    }

    Write-Host "[SG-16] Starting Social Growth local Web Console on http://127.0.0.1:$Port"
    Write-Host "[SG-16] Open http://127.0.0.1:$Port in your browser (Press Ctrl+C to stop)."
    & py -3 scripts/web_console.py --host 127.0.0.1 --port $Port
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}

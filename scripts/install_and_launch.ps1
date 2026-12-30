<#
.SYNOPSIS
    One-click Windows installer, desktop shortcut + silent logon auto-start registrar, and detached launcher
    for Social Growth local Web Console (http://127.0.0.1:8787, DRAFT_ONLY = True).
.DESCRIPTION
    Designed for zero-friction invocation from WorkBuddy / Cursor / Trae / Antigravity / Claude Code or direct double-click.
    - Runs scripts/bootstrap_windows.ps1 (unless -SkipBootstrap)
    - Creates a Desktop shortcut ("AI增长工作台.lnk") for one-click future launches
    - Registers a silent logon auto-start shortcut in the current user's Windows Startup folder (no UAC admin needed)
    - Launches the local Web Console strictly on 127.0.0.1:<Port> in detached background mode (NEVER blocks AI terminal)
    - Polls http://127.0.0.1:<Port>/api/projects until HTTP 200 and opens the browser automatically (unless -NoBrowser)
    NEVER exposes public network interfaces, NEVER modifies Windows Firewall, NEVER prints secrets.
#>
[CmdletBinding()]
param(
    [int]$Port = 8787,
    [switch]$NoBrowser,
    [switch]$SkipBootstrap,
    [switch]$SkipAutoStart,
    [switch]$SkipShortcut,
    [switch]$Restart
)

$ErrorActionPreference = "Continue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BootstrapScript = Join-Path $PSScriptRoot "bootstrap_windows.ps1"
$StartScript = Join-Path $PSScriptRoot "start_console.ps1"
$SelfScript = Join-Path $PSScriptRoot "install_and_launch.ps1"
$ConsoleUrl = "http://127.0.0.1:$Port/"

function Test-ConsoleReady {
    param([int]$TargetPort)
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$TargetPort/api/projects" -UseBasicParsing -TimeoutSec 2
        return ($resp.StatusCode -eq 200)
    }
    catch {
        return $false
    }
}

function Stop-ExistingConsole {
    param([int]$TargetPort)
    try {
        $conns = Get-NetTCPConnection -LocalAddress "127.0.0.1" -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) {
                Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
            }
        }
        Start-Sleep -Milliseconds 500
    }
    catch {
        # Best-effort cleanup
    }
}

function New-WindowsShortcut {
    param(
        [string]$ShortcutPath,
        [string]$Arguments,
        [string]$Description
    )
    try {
        $parentDir = Split-Path -Parent $ShortcutPath
        if (-not (Test-Path $parentDir)) {
            New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
        }
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut($ShortcutPath)
        $lnk.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        $lnk.Arguments = $Arguments
        $lnk.WorkingDirectory = $RepoRoot
        $lnk.WindowStyle = 7
        $lnk.Description = $Description
        $lnk.Save()
        return $true
    }
    catch {
        Write-Host "[WARN] Failed to create shortcut $ShortcutPath : $_" -ForegroundColor Yellow
        return $false
    }
}

function Start-ConsoleDetached {
    param([int]$TargetPort)
    $cmdArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$StartScript`" -Port $TargetPort"
    $fullCmd = "powershell.exe $cmdArgs"
    try {
        $wmiRes = Invoke-WmiMethod -Class Win32_Process -Name Create -ArgumentList $fullCmd -ErrorAction Stop
        if ($wmiRes -and $wmiRes.ReturnValue -eq 0) {
            Write-Host "[LAUNCH] Started detached console via Win32_Process (PID=$($wmiRes.ProcessId))." -ForegroundColor Cyan
            return $true
        }
    }
    catch {
        # Fall back to Start-Process when WMI is restricted
    }
    try {
        Start-Process -FilePath "powershell.exe" -ArgumentList $cmdArgs -WorkingDirectory $RepoRoot -WindowStyle Hidden | Out-Null
        Write-Host "[LAUNCH] Started detached console via Start-Process." -ForegroundColor Cyan
        return $true
    }
    catch {
        Write-Host "[ERROR] Could not launch background console: $_" -ForegroundColor Red
        return $false
    }
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Social Growth One-Click Install & Launch (Windows)" -ForegroundColor Cyan
Write-Host " RepoRoot: $RepoRoot" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# Step 1: Environment bootstrap
if (-not $SkipBootstrap) {
    if (Test-Path $BootstrapScript) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $BootstrapScript
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] Bootstrap check reported missing required dependencies. Please inspect output above." -ForegroundColor Red
            exit $LASTEXITCODE
        }
    }
}

# Step 2: Desktop shortcut (double-click to start & open browser silently)
$DesktopShortcutPath = ""
if (-not $SkipShortcut) {
    $desktopDir = [Environment]::GetFolderPath("Desktop")
    if ($desktopDir) {
        $DesktopShortcutPath = Join-Path $desktopDir "AI增长工作台.lnk"
        $deskArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$SelfScript`" -Port $Port -SkipBootstrap -SkipShortcut -SkipAutoStart"
        if (New-WindowsShortcut -ShortcutPath $DesktopShortcutPath -Arguments $deskArgs -Description "启动 AI 多平台内容增长工作台 (127.0.0.1:$Port)") {
            Write-Host "[SHORTCUT] Desktop shortcut ready: $DesktopShortcutPath" -ForegroundColor Green
        }
    }
}

# Step 3: Silent logon auto-start via Windows Startup folder (zero UAC prompt)
$AutoStartPath = ""
if (-not $SkipAutoStart) {
    $startupDir = [Environment]::GetFolderPath("Startup")
    if ($startupDir) {
        $AutoStartPath = Join-Path $startupDir "AI增长工作台-静默自启.lnk"
        $bootArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$SelfScript`" -Port $Port -SkipBootstrap -NoBrowser -SkipShortcut -SkipAutoStart"
        if (New-WindowsShortcut -ShortcutPath $AutoStartPath -Arguments $bootArgs -Description "开机静默后台启动 AI 增长工作台 (127.0.0.1:$Port)") {
            Write-Host "[AUTOSTART] Silent logon auto-start enabled: $AutoStartPath" -ForegroundColor Green
        }
    }
}

# Step 4: Start or restart local loopback console in detached background
if ($Restart) {
    Stop-ExistingConsole -TargetPort $Port
}

$ready = Test-ConsoleReady -TargetPort $Port
if (-not $ready) {
    $launched = Start-ConsoleDetached -TargetPort $Port
    if (-not $launched) {
        exit 1
    }
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 450
        if (Test-ConsoleReady -TargetPort $Port) {
            $ready = $true
            break
        }
    }
}

if (-not $ready) {
    Write-Host "[ERROR] Console did not become ready on $ConsoleUrl within 20 seconds." -ForegroundColor Red
    exit 1
}

# Step 5: Open default browser
if (-not $NoBrowser) {
    try {
        Start-Process $ConsoleUrl | Out-Null
    }
    catch {
        Write-Host "[WARN] Please open $ConsoleUrl manually in your browser." -ForegroundColor Yellow
    }
}

$ExtDir = Join-Path $RepoRoot "browser_extension"
Write-Host ""
Write-Host "[READY] Social Growth Console is live at: $ConsoleUrl (DRAFT_ONLY = True, loopback-only)" -ForegroundColor Green
if ($DesktopShortcutPath) { Write-Host "[READY] Desktop Shortcut : $DesktopShortcutPath" -ForegroundColor Green }
if ($AutoStartPath) { Write-Host "[READY] Logon Auto-Start : $AutoStartPath" -ForegroundColor Green }
Write-Host "[READY] Browser Extension: $ExtDir" -ForegroundColor Green
Write-Host "[NEXT]  Open $ConsoleUrl -> follow the 2-step quick start card (paste activation token + enter brand intro)." -ForegroundColor Cyan
exit 0

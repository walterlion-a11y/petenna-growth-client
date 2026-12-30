<#
.SYNOPSIS
    Windows one-click environment bootstrap & health check for social-growth (PowerShell 5.1 compatible).
.DESCRIPTION
    Checks/installs Python 3.11+, FFmpeg, Edge/Chrome browser, Python deps (playwright, edge-tts, yt-dlp, Pillow)
    with domestic pip mirror fallback and automatic PATH refresh after winget installs,
    and initializes .env (pre-filled with official gateway URL) / config/enabled from example templates.
    NEVER modifies Windows Firewall, NEVER exposes public network ports, NEVER writes real secrets.
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$SkipWinget
)

$ErrorActionPreference = "Continue"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$DefaultGatewayUrl = "https://www.petenna.com/sg-api"

function Test-Cmd {
    param([string]$Name)
    return ($null -ne (Get-Command $Name -ErrorAction SilentlyContinue))
}

function Refresh-ProcessPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($machinePath) { $parts += $machinePath }
    if ($userPath) { $parts += $userPath }
    if ($parts.Count -gt 0) {
        $env:Path = ($parts -join ";")
    }
}

function Find-EdgeExe {
    $candidates = @(
        "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "C:\Program Files\Google\Chrome\Application\chrome.exe",
        "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    if (Test-Cmd "msedge.exe") { return (Get-Command "msedge.exe").Source }
    if (Test-Cmd "msedge") { return (Get-Command "msedge").Source }
    if (Test-Cmd "chrome.exe") { return (Get-Command "chrome.exe").Source }
    return $null
}

function Get-PythonInfo {
    if (Test-Cmd "py") {
        $ver = (& py -3 --version 2>&1) -join " "
        if ($LASTEXITCODE -eq 0 -and $ver -match "Python\s+(\d+)\.(\d+)") {
            return @{ Found = $true; Cmd = "py"; Args = @("-3"); Version = $ver.Trim(); Major = [int]$matches[1]; Minor = [int]$matches[2] }
        }
    }
    if (Test-Cmd "python") {
        $src = (Get-Command "python" -ErrorAction SilentlyContinue).Source
        if ($src -and ($src -notmatch "WindowsApps\\python\.exe$")) {
            $ver = (& python --version 2>&1) -join " "
            if ($LASTEXITCODE -eq 0 -and $ver -match "Python\s+(\d+)\.(\d+)") {
                return @{ Found = $true; Cmd = "python"; Args = @(); Version = $ver.Trim(); Major = [int]$matches[1]; Minor = [int]$matches[2] }
            }
        }
    }
    $fallbackGlobs = @(
        "$env:LOCALAPPDATA\Programs\Python\Python31*\python.exe",
        "C:\Python31*\python.exe"
    )
    foreach ($glob in $fallbackGlobs) {
        $found = Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
        if ($found) {
            $ver = (& $found.FullName --version 2>&1) -join " "
            if ($LASTEXITCODE -eq 0 -and $ver -match "Python\s+(\d+)\.(\d+)") {
                return @{ Found = $true; Cmd = $found.FullName; Args = @(); Version = $ver.Trim(); Major = [int]$matches[1]; Minor = [int]$matches[2] }
            }
        }
    }
    return @{ Found = $false; Cmd = ""; Args = @(); Version = ""; Major = 0; Minor = 0 }
}

function Install-ViaWinget {
    param(
        [string]$PackageId,
        [string]$Label
    )
    if ($CheckOnly -or $SkipWinget) { return }
    if (-not (Test-Cmd "winget")) {
        Write-Host "[WARN] winget not found; please install $Label manually." -ForegroundColor Yellow
        return
    }
    Write-Host "[INSTALL] Installing $Label via winget ($PackageId)..." -ForegroundColor Cyan
    & winget install --id $PackageId -e --silent --accept-source-agreements --accept-package-agreements
    Refresh-ProcessPath
}

function Install-PythonDepsWithFallback {
    param([hashtable]$PyInfo)
    $pkgs = @("playwright", "edge-tts", "yt-dlp", "Pillow")
    $mirrors = @(
        @{ Name = "Tsinghua Mirror"; Args = @("-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn") },
        @{ Name = "Aliyun Mirror"; Args = @("-i", "https://mirrors.aliyun.com/pypi/simple", "--trusted-host", "mirrors.aliyun.com") },
        @{ Name = "Official PyPI"; Args = @() }
    )
    foreach ($m in $mirrors) {
        Write-Host "[INSTALL] Installing Python packages via $($m.Name): playwright, edge-tts, yt-dlp, Pillow..." -ForegroundColor Cyan
        $pipArgs = @()
        $pipArgs += $PyInfo.Args
        $pipArgs += @("-m", "pip", "install", "--upgrade", "--timeout", "60")
        $pipArgs += $m.Args
        $pipArgs += $pkgs
        & $PyInfo.Cmd @pipArgs
        if ($LASTEXITCODE -eq 0) {
            return $true
        }
        Write-Host "[WARN] $($m.Name) failed (exit=$LASTEXITCODE), trying next mirror..." -ForegroundColor Yellow
    }
    return $false
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " social-growth Windows Bootstrap (CheckOnly=$CheckOnly)" -ForegroundColor Cyan
Write-Host " RepoRoot: $RepoRoot" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Python 3.11+
$pyInfo = Get-PythonInfo
$pyOk = $pyInfo.Found -and (($pyInfo.Major -gt 3) -or ($pyInfo.Major -eq 3 -and $pyInfo.Minor -ge 11))
if (-not $pyOk) {
    Install-ViaWinget -PackageId "Python.Python.3.12" -Label "Python 3.12"
    $pyInfo = Get-PythonInfo
    $pyOk = $pyInfo.Found -and (($pyInfo.Major -gt 3) -or ($pyInfo.Major -eq 3 -and $pyInfo.Minor -ge 11))
}

# 2. FFmpeg (required for short video synthesis)
$ffmpegOk = Test-Cmd "ffmpeg"
if (-not $ffmpegOk) {
    Install-ViaWinget -PackageId "Gyan.FFmpeg" -Label "FFmpeg"
    $ffmpegOk = Test-Cmd "ffmpeg"
}

# 3. Node.js (optional — never slow down first-time setup by forcing install)
$nodeOk = Test-Cmd "node"

# 4. Microsoft Edge / Chrome
$edgePath = Find-EdgeExe
$edgeOk = ($null -ne $edgePath)

# 5. Python packages: playwright, edge-tts, yt-dlp, Pillow
$pipDepsOk = $false
if ($pyInfo.Found) {
    & $pyInfo.Cmd @($pyInfo.Args + @("-c", "import playwright, edge_tts, yt_dlp, PIL")) 2>$null
    if ($LASTEXITCODE -eq 0) {
        $pipDepsOk = $true
    }
    if ((-not $pipDepsOk) -and (-not $CheckOnly)) {
        [void](Install-PythonDepsWithFallback -PyInfo $pyInfo)
        & $pyInfo.Cmd @($pyInfo.Args + @("-c", "import playwright, edge_tts, yt_dlp, PIL")) 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pipDepsOk = $true
        }
    }
}

# 6. Config templates (.env and config/enabled)
$envPath = Join-Path $RepoRoot ".env"
$envExample = Join-Path $RepoRoot ".env.example"
if ((-not (Test-Path $envPath)) -and (-not $CheckOnly) -and (Test-Path $envExample)) {
    $rawEnv = Get-Content -Path $envExample -Raw -Encoding UTF8
    if ($rawEnv -match "(?m)^SG_GATEWAY_URL=\s*$") {
        $rawEnv = [regex]::Replace($rawEnv, "(?m)^SG_GATEWAY_URL=\s*$", "SG_GATEWAY_URL=$DefaultGatewayUrl")
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($envPath, $rawEnv, $utf8NoBom)
    Write-Host "[INIT] Created .env from .env.example (official gateway pre-configured)." -ForegroundColor Green
}
$envOk = Test-Path $envPath

$flagPath = Join-Path $RepoRoot "config\enabled"
$flagExample = Join-Path $RepoRoot "config\enabled.example"
if ((-not (Test-Path $flagPath)) -and (-not $CheckOnly) -and (Test-Path $flagExample)) {
    $flagDir = Split-Path -Parent $flagPath
    if (-not (Test-Path $flagDir)) { New-Item -ItemType Directory -Path $flagDir -Force | Out-Null }
    Copy-Item $flagExample $flagPath
    Write-Host "[INIT] Created config/enabled from config/enabled.example." -ForegroundColor Green
}
$flagOk = Test-Path $flagPath

function Write-CheckLine {
    param([string]$Name, [bool]$Ok, [string]$Detail)
    if ($Ok) {
        Write-Host ("  [OK]      {0,-20} {1}" -f $Name, $Detail) -ForegroundColor Green
    } else {
        Write-Host ("  [MISSING] {0,-20} {1}" -f $Name, $Detail) -ForegroundColor Red
    }
}

Write-Host ""
Write-Host "Environment Health Summary:" -ForegroundColor White
Write-CheckLine -Name "Python 3.11+" -Ok $pyOk -Detail $(if ($pyInfo.Found) { $pyInfo.Version } else { "Not found" })
Write-CheckLine -Name "FFmpeg" -Ok $ffmpegOk -Detail $(if ($ffmpegOk) { "Available in PATH" } else { "Required for short video synthesis" })
Write-CheckLine -Name "Node.js (Optional)" -Ok $true -Detail $(if ($nodeOk) { "Available in PATH" } else { "Not required for normal usage" })
Write-CheckLine -Name "Edge/Chrome" -Ok $edgeOk -Detail $(if ($edgeOk) { $edgePath } else { "Install Microsoft Edge or Chrome" })
Write-CheckLine -Name "Python Packages" -Ok $pipDepsOk -Detail "playwright, edge-tts, yt-dlp, Pillow"
Write-CheckLine -Name ".env File" -Ok $envOk -Detail $(if ($envOk) { $envPath } else { "Copy .env.example -> .env" })
Write-CheckLine -Name "config/enabled" -Ok $flagOk -Detail $(if ($flagOk) { $flagPath } else { "Copy config/enabled.example -> config/enabled" })

Write-Host ""
Write-Host "Next step (loopback-only 127.0.0.1:8787, DRAFT_ONLY = True):" -ForegroundColor Cyan
Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_and_launch.ps1" -ForegroundColor White

if ($pyOk -and $edgeOk -and $pipDepsOk) {
    exit 0
}
exit 1

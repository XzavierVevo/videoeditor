#Requires -Version 5.1
<#
.SYNOPSIS
  Install Node LTS, JDK 17, Python venv, pip deps, Playwright Chromium, Appium 2 + UiAutomator2.
  Run from repo root:  powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1

.PARAMETER InstallAndroidStudio
  If set, runs: winget install Google.AndroidStudio (large download).

.PARAMETER SkipWinget
  Skip winget installs (use when Node/JDK already present).
#>
param(
    [switch] $InstallAndroidStudio,
    [switch] $SkipWinget
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PkgDir = Join-Path $RepoRoot "tiktok_spark_pipeline"
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$VenvPip = Join-Path $RepoRoot ".venv\Scripts\pip.exe"

Write-Host "Repo root: $RepoRoot"

if (-not $SkipWinget) {
    Write-Host "Installing Node.js LTS and Microsoft OpenJDK 17 via winget (may prompt / need admin)..."
    winget install -e --id OpenJS.NodeJS.LTS --accept-package-agreements --accept-source-agreements
    winget install -e --id Microsoft.OpenJDK.17 --accept-package-agreements --accept-source-agreements
    if ($InstallAndroidStudio) {
        winget install -e --id Google.AndroidStudio --accept-package-agreements --accept-source-agreements
    }
}

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "Python not on PATH. Install Python 3.10+ from python.org or: winget install Python.Python.3.12"
    exit 1
}

Write-Host "Creating venv at $RepoRoot\.venv ..."
python -m venv (Join-Path $RepoRoot ".venv")

Write-Host "pip install -e tiktok_spark_pipeline ..."
& $VenvPip install -U pip
& $VenvPip install -e $PkgDir

Write-Host "playwright install chromium ..."
& $VenvPython -m playwright install chromium

Push-Location $PkgDir
try {
    Write-Host "npm install (Appium 2) ..."
    npm install
    Write-Host "appium driver install uiautomator2 (Appium 3) ..."
    npx appium driver install uiautomator2
    npx appium driver list
}
finally {
    Pop-Location
}

Write-Host ""
Write-Host "Done. Next:"
Write-Host "  - Add Android SDK platform-tools to PATH (via Android Studio SDK Manager)."
Write-Host "  - Set JAVA_HOME to JDK 17 if Appium complains."
Write-Host "  - Run: .\.venv\Scripts\python.exe -m tiktok_spark_pipeline verify --config path\to\pipeline.yaml"
Write-Host "  - Optional: .\scripts\sanity_check.ps1"

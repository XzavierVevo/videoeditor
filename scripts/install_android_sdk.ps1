#Requires -Version 5.1
<#
.SYNOPSIS
  Optional: install Android SDK command-line tools + platform-tools + emulator via sdkmanager.
  Requires ANDROID_SDK_ROOT or ANDROID_HOME pointing at an SDK root that contains cmdline-tools.

  If this fails (licenses, paths), use Android Studio's SDK Manager once — see README.

.EXAMPLE
  $env:ANDROID_SDK_ROOT = "$env:LOCALAPPDATA\Android\Sdk"
  .\scripts\install_android_sdk.ps1
#>
param(
    [string] $ApiLevel = "34"
)

$ErrorActionPreference = "Stop"
$SdkRoot = $env:ANDROID_SDK_ROOT
if (-not $SdkRoot) { $SdkRoot = $env:ANDROID_HOME }
if (-not $SdkRoot -or -not (Test-Path $SdkRoot)) {
    Write-Host "Set ANDROID_SDK_ROOT or ANDROID_HOME to your Android SDK path (e.g. %LOCALAPPDATA%\Android\Sdk)."
    exit 1
}

$SdkManager = Get-ChildItem -Path $SdkRoot -Recurse -Filter "sdkmanager.bat" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $SdkManager) {
    Write-Host "sdkmanager.bat not found under $SdkRoot. Install Android Studio and SDK command-line tools first."
    exit 1
}

Write-Host "Using sdkmanager: $($SdkManager.FullName)"
# Accept licenses (best-effort)
cmd /c "echo y | `"$($SdkManager.FullName)`" --licenses"

$packages = @(
    "platform-tools",
    "emulator",
    "platforms;android-$ApiLevel",
    "system-images;android-$ApiLevel;google_apis_playstore;x86_64"
)
foreach ($p in $packages) {
    Write-Host "Installing $p ..."
    & $SdkManager.FullName $p
}

Write-Host "Create an AVD with Android Studio AVD Manager (Google Play image recommended)."

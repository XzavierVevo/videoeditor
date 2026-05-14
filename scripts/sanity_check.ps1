#Requires -Version 5.1
$ErrorActionPreference = "Continue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PkgDir = Join-Path $RepoRoot "tiktok_spark_pipeline"
$exitCode = 0

Write-Host "== python (venv) =="
try { & $VenvPython --version } catch { Write-Host $_; $exitCode = 1 }

Write-Host "== playwright =="
try { & $VenvPython -m playwright --version } catch { Write-Host $_; $exitCode = 1 }

Write-Host "== adb =="
try { adb version } catch { Write-Host "adb not on PATH"; $exitCode = 1 }

Write-Host "== node =="
try { node --version } catch { Write-Host $_; $exitCode = 1 }

Write-Host "== npx appium =="
try {
    Push-Location $PkgDir
    npx appium --version
    npx appium driver list
    Pop-Location
} catch {
    Write-Host $_
    $exitCode = 1
    Pop-Location
}

exit $exitCode

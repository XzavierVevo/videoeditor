@echo off
title TikTok-style caption burner
cd /d "%~dp0"

REM Prefer py launcher on Windows if python is not on PATH
where python >nul 2>&1 && goto run_python
where py >nul 2>&1 && goto run_py

echo Python was not found. Install Python 3.10+ from python.org and ensure "Add to PATH" is checked.
pause
exit /b 1

:run_python
python -m caption_tool
goto end

:run_py
py -3 -m caption_tool

:end
if errorlevel 1 pause

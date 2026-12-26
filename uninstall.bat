@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Cannot remove the startup entry because Python is missing. Restore .venv or run install.bat first.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\local_bridge.py" disable
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo Could not detach REAPER. Keep this folder and check the error above.
if "%RC%"=="0" echo Remove this reaper MCP entry from your AI app, then delete this folder.
pause
exit /b %RC%

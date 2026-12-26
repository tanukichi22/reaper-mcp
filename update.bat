@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Run install.bat first.
    if /i not "%~1"=="--check" pause
    exit /b 1
)
if /i not "%~1"=="--check" goto update
"%~dp0.venv\Scripts\python.exe" -I "%~dp0scripts\update.py" --check
exit /b %ERRORLEVEL%

:update
rem Read the final block before Python replaces this batch file.
(
    "%~dp0.venv\Scripts\python.exe" -I "%~dp0scripts\update.py"
    if errorlevel 1 (
        pause
        "%ComSpec%" /d /c exit 1
    ) else (
        pause
    )
)

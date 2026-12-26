@echo off
setlocal DisableDelayedExpansion
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1" -InstallTranscribe %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo Setup failed. See above.
pause
exit /b %RC%

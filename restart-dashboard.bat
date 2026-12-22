@echo off
REM ===========================================================================
REM  Restart the Hardware Predictive Maintenance dashboard cleanly.
REM
REM  A running backend never picks up code changes, and a backend launched under
REM  the TensorFlow-less .venv can never load the LSTM bundle (the card is then
REM  stuck on "Collecting telemetry"). This stops any backend holding the
REM  dashboard ports, then hands off to run-dashboard-admin.bat, which re-selects
REM  the interpreter that actually has TensorFlow. One UAC prompt.
REM ===========================================================================

REM --- Re-launch elevated if we are not already Administrator ----------------
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

cd /d "%~dp0"

echo Stopping any dashboard backend on ports 3200 / 3210 / 8088 / 8100 ...
powershell -NoProfile -Command ^
  "Get-NetTCPConnection -State Listen -LocalPort 3200,3201,3205,3210,8088,8089,8095,8100 -ErrorAction SilentlyContinue | " ^
  "Select-Object -ExpandProperty OwningProcess -Unique | " ^
  "ForEach-Object { try { Stop-Process -Id $_ -Force -ErrorAction Stop; Write-Host ('  stopped PID ' + $_) } catch {} }"

REM Give the OS a moment to release the sockets before Reflex rebinds them.
powershell -NoProfile -Command "Start-Sleep -Seconds 2"

echo.
echo Relaunching the dashboard ...
call "%~dp0run-dashboard-admin.bat"

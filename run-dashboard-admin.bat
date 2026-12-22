@echo off
REM ===========================================================================
REM  Hardware Predictive Maintenance dashboard -- self-elevating launcher.
REM
REM  Reading SMART data off a disk on Windows requires Administrator. This
REM  script relaunches itself elevated (one UAC prompt), points the app at the
REM  installed smartctl, and starts Reflex. Double-click it, approve the prompt,
REM  then open http://localhost:3000.
REM ===========================================================================

REM --- Re-launch elevated if we are not already Administrator ----------------
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

REM --- From here on we are elevated ------------------------------------------
cd /d "%~dp0"

REM smartctl is installed here by the smartmontools MSI; override if yours differs.
set "HW_SMARTCTL=C:\Program Files\smartmontools\bin\smartctl.exe"

REM Force UTF-8 so Reflex's first-run install spinner does not crash the
REM legacy Windows console (cp1252 cannot encode its braille glyphs).
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "TF_ENABLE_ONEDNN_OPTS=0"
set "TF_CPP_MIN_LOG_LEVEL=2"

REM Prefer the project virtualenv's Python when present, else fall back to PATH.
REM But the LSTM forecaster needs TensorFlow: if the chosen interpreter lacks it,
REM the bundle never loads and the dashboard runs trend-only. So after picking a
REM Python, probe for TensorFlow, and if it is missing switch to the system
REM interpreter that has it -- that is what makes forecasting live on open.
set "PYEXE=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PYEXE=%~dp0.venv\Scripts\python.exe"

"%PYEXE%" -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('tensorflow') else 1)" >nul 2>&1
if %errorlevel% neq 0 (
    if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
        echo   note: virtualenv lacks TensorFlow; using system Python for live forecasting.
        set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    ) else (
        echo   warning: TensorFlow not found in any interpreter; forecaster will run trend-only.
    )
)

echo.
echo Clearing any existing processes on ports 3205 / 8095 ...
powershell -NoProfile -Command ^
  "Get-NetTCPConnection -State Listen -LocalPort 3200,3201,3205,8088,8089,8095 -ErrorAction SilentlyContinue | " ^
  "Select-Object -ExpandProperty OwningProcess -Unique | " ^
  "ForEach-Object { try { Stop-Process -Id $_ -Force -ErrorAction Stop } catch {} }"
powershell -NoProfile -Command "Start-Sleep -Seconds 1"

REM Dynamically resolve guaranteed free ports for frontend and backend so
REM lingering sockets in TimeWait/CloseWait state never block startup.
set "FE_PORT=3210"
set "BE_PORT=8100"
for /f "tokens=1,2" %%a in ('"%PYEXE%" -c "import socket; get_port = lambda p: next(port for port in range(p, p + 50) if (lambda s: (s.bind(('0.0.0.0', port)), s.close(), True)[2] if True else False)(socket.socket())); print(get_port(3210), get_port(8100))" 2^>nul') do (
    set "FE_PORT=%%a"
    set "BE_PORT=%%b"
)

echo.
echo   smartctl : %HW_SMARTCTL%
echo   python   : %PYEXE%
echo   URL      : http://localhost:%FE_PORT%
echo   backend  : http://localhost:%BE_PORT%
echo.
echo Starting the dashboard (Ctrl+C to stop)...
echo.

"%PYEXE%" -m reflex run --frontend-port %FE_PORT% --backend-port %BE_PORT%

REM Keep the window open if Reflex exits so any error stays readable.
echo.
echo Dashboard stopped.
pause

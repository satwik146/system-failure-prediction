@echo off
REM ===========================================================================
REM  Network Hardware Telemetry Agent Client Launcher
REM ===========================================================================
title Hardware Telemetry Agent Client
cd /d "%~dp0"

echo ===========================================================================
echo   HARDWARE FAILURE DETECTION - REMOTE TELEMETRY AGENT
echo   Deploy and stream real-time metrics to Central Controller Dashboard
echo ===========================================================================
echo.

REM If compiled executable exists, prioritize standalone execution
if exist "NetworkAgent.exe" (
    echo Launching standalone Windows executable...
    NetworkAgent.exe %*
    goto :end
)
if exist "network_agent.exe" (
    echo Launching standalone Windows executable...
    network_agent.exe %*
    goto :end
)

set "PYEXE=python"
where python >nul 2>&1
if %errorlevel% neq 0 (
    where py >nul 2>&1
    if %errorlevel% equ 0 (
        set "PYEXE=py"
    ) else (
        echo [ERROR] Neither NetworkAgent.exe nor Python was found on this system!
        echo Please ensure NetworkAgent.exe is in this folder, or install Python 3.7+
        pause
        exit /b 1
    )
)

echo Checking optional high-accuracy psutil library...
"%PYEXE%" -c "import psutil" >nul 2>&1
if %errorlevel% neq 0 (
    echo [*] Installing psutil for high-precision sensor collection...
    "%PYEXE%" -m pip install psutil --quiet
)

echo.
echo Launching telemetry collection client...
"%PYEXE%" network_agent.py %*

:end
if %errorlevel% neq 0 (
    echo.
    echo Agent exited with code %errorlevel%.
    pause
)

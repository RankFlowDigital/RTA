@echo off
setlocal
cd /d "%~dp0"
set "PORT=8000"
if exist ".env" for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do if /i "%%a"=="PORT" set "PORT=%%b"
if exist "%~dp0service\installed.flag" (
    echo RTA runs as a background service. Stopping it through the service so it is not restarted ...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\rta-control.ps1" -Action stop
    exit /b 0
)
echo === Stopping every running copy of Local Attendance ^& Payroll Tracker (port %PORT%) ===
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_app.ps1" -Port %PORT%
echo.
pause

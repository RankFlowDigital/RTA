@echo off
setlocal
cd /d "%~dp0"
set "PORT=8000"
if exist ".env" for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do if /i "%%a"=="PORT" set "PORT=%%b"
echo === Stopping every running copy of Local Attendance ^& Payroll Tracker (port %PORT%) ===
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_app.ps1" -Port %PORT%
echo.
pause

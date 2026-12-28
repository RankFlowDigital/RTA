@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Local Attendance ^& Payroll Tracker

rem ============================================================================
rem  run.bat  -  one-file setup + launcher (safe to run manually or from Task Scheduler)
rem
rem   1. Finds Python 3.11+ (fails clearly if missing)
rem   2. Creates .venv on first run
rem   3. Verifies every dependency is importable and requirements.txt is unchanged;
rem      installs/updates ONLY when something is missing or changed
rem   4. Creates .env and data/exports/backups/logs folders if missing
rem   5. Stops ANY copy of this app that is already running (old window, Task Scheduler
rem      instance, other user) - asking for administrator permission if Windows refuses
rem   6. Starts the app; opens the browser (OPEN_BROWSER=true in .env)
rem   Any failure keeps this window open and prints the exact error.
rem
rem   run.bat setup   -> do steps 1-4 only (install/verify) and exit without starting
rem ============================================================================

set "MODE=%~1"
set "VENV_PY=.venv\Scripts\python.exe"
set "STAMP=.venv\requirements.stamp"

echo === Local Attendance ^& Payroll Tracker ===
echo.

rem ---------------------------------------------------------------- 1. Python
set "PY="
if exist "%VENV_PY%" goto :have_venv
where py >nul 2>&1 && (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    where python >nul 2>&1 && (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=python"
    )
)
if not defined PY (
    echo [ERROR] Python 3.11 or newer was not found on this PC.
    echo         Install it from https://www.python.org/downloads/windows/ and tick
    echo         "Add python.exe to PATH" during installation, then run run.bat again.
    goto :fail
)

rem ---------------------------------------------------------------- 2. venv
echo [setup] Creating virtual environment in .venv ...
%PY% -m venv .venv
if errorlevel 1 (
    echo [ERROR] Could not create the virtual environment. See the message above.
    goto :fail
)

:have_venv
"%VENV_PY%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] The .venv folder uses an old Python. Delete the .venv folder and run run.bat again.
    goto :fail
)

rem ---------------------------------------------------------------- 3. dependencies
set "NEED_INSTALL=0"
if not exist "%STAMP%" set "NEED_INSTALL=1"
if "%NEED_INSTALL%"=="0" (
    fc /b "requirements.txt" "%STAMP%" >nul 2>&1
    if errorlevel 1 set "NEED_INSTALL=1"
)
if "%NEED_INSTALL%"=="0" (
    "%VENV_PY%" -c "import fastapi, uvicorn, sqlalchemy, jinja2, multipart, itsdangerous, apscheduler, openpyxl, dotenv" >nul 2>&1
    if errorlevel 1 set "NEED_INSTALL=1"
)

if "%NEED_INSTALL%"=="1" (
    echo [setup] Installing / updating dependencies ^(first run or requirements changed^) ...
    "%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PY%" -m pip install --retries 2 --timeout 20 -r requirements.txt
    if errorlevel 1 goto :pip_failed
    "%VENV_PY%" -c "import fastapi, uvicorn, sqlalchemy, jinja2, multipart, itsdangerous, apscheduler, openpyxl, dotenv"
    if errorlevel 1 (
        echo.
        echo [ERROR] A required package is still missing after installation. See the error above.
        goto :fail
    )
    copy /y "requirements.txt" "%STAMP%" >nul
    echo [setup] Dependencies OK.
) else (
    echo [ok] Dependencies already installed.
)
goto :deps_done

:pip_failed
rem pip could not download (usually no internet). Start anyway if everything required is already present.
"%VENV_PY%" -c "import fastapi, uvicorn, sqlalchemy, jinja2, multipart, itsdangerous, apscheduler, openpyxl, dotenv" >nul 2>&1
if errorlevel 1 (
    echo.
    echo [ERROR] A required package is missing and could not be downloaded. See the pip output above.
    echo         Check the internet connection, then run run.bat again.
    goto :fail
)
echo.
echo [WARN] pip could not download updates ^(no internet?^). All REQUIRED packages are present,
echo        so the app will start anyway. The update is retried the next time run.bat starts.
echo.

:deps_done

rem Optional: friendly LAN name (http://attendance.local). Never blocks startup.
"%VENV_PY%" -c "import zeroconf" >nul 2>&1
if errorlevel 1 (
    echo [setup] Installing optional package for the attendance.local name ...
    "%VENV_PY%" -m pip install --retries 1 --timeout 15 "zeroconf>=0.130" >nul 2>&1
    "%VENV_PY%" -c "import zeroconf" >nul 2>&1
    if errorlevel 1 echo [WARN] attendance.local name unavailable until the PC is online; use the IP link for now.
)

rem ---------------------------------------------------------------- 4. config + folders
if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [setup] Created .env from .env.example ^(edit it to change the port^).
)
for %%d in (data exports\payroll exports\monthly exports\attendance backups logs) do if not exist "%%d" mkdir "%%d"

if /i "%MODE%"=="setup" (
    echo.
    echo Setup complete. Run run.bat to start the app.
    goto :done
)

rem ---------------------------------------------------------------- 5. stop any running copy
set "HOST=0.0.0.0"
set "PORT=8000"
set "OPEN_BROWSER=true"
set "PUBLIC_BASE_URL="
for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if /i "%%a"=="HOST" set "HOST=%%b"
    if /i "%%a"=="PORT" set "PORT=%%b"
    if /i "%%a"=="OPEN_BROWSER" set "OPEN_BROWSER=%%b"
    if /i "%%a"=="PUBLIC_BASE_URL" set "PUBLIC_BASE_URL=%%b"
)
rem The browser opens the online address when there is one: with the device lock on, each address is a separate
rem device for the browser, so always using the same address keeps the admin's approved device.
set "OPEN_URL=http://localhost:%PORT%"
if defined PUBLIC_BASE_URL set "OPEN_URL=%PUBLIC_BASE_URL%"

rem Installed as a background service (RTA-Control.bat -> Install)? Then the service runs the app: restart it so
rem an update is loaded, instead of starting a second copy in this window.
if exist "%~dp0service\installed.flag" (
    echo.
    echo [service] RTA runs as a background service on this PC ^(starts with Windows, restarts itself^).
    echo           Restarting it so any update is loaded ...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\rta-control.ps1" -Action restart
    if /i "%OPEN_BROWSER%"=="true" start "" %OPEN_URL%
    echo.
    echo Status, stop and restart: double-click RTA-Control.bat in this folder.
    goto :done
)

echo [check] Stopping any copy of the app that is already running ...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_app.ps1" -Port %PORT%
if errorlevel 1 (
    echo.
    echo [ERROR] An old copy of the app is still running and could not be stopped. See the message above.
    goto :fail
)

rem ---------------------------------------------------------------- 6. start
echo.
if defined PUBLIC_BASE_URL echo Online (everyone): %PUBLIC_BASE_URL%
echo Admin (this PC):  http://localhost:%PORT%
echo Employees (LAN):  http://attendance.local:%PORT%
for /f "tokens=2 delims=:" %%A in ('ipconfig ^| findstr /c:"IPv4 Address"') do echo                   or http://%%A:%PORT%  (this PC's current IP)
echo Press Ctrl+C to stop.
echo.

if /i "%OPEN_BROWSER%"=="true" (
    start "" /b cmd /c "timeout /t 5 /nobreak >nul & start "" %OPEN_URL%"
)

"%VENV_PY%" -m uvicorn app.main:app --host %HOST% --port %PORT%
set "RC=%errorlevel%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] The application stopped with exit code %RC%. See the messages above.
    echo         Common causes: the port is already in use ^(change PORT in .env^), or a Python error printed above.
    goto :fail
)
echo.
echo The application was stopped.
goto :done

:fail
echo.
echo Press any key to close this window.
pause >nul
exit /b 1

:done
pause
exit /b 0

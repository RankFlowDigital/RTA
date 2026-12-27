@echo off
setlocal
cd /d "%~dp0"
rem Registers a Task Scheduler task so the attendance server starts automatically when this user logs on
rem (for example after a power outage, once the PC boots and you sign in). run.bat then stops any leftover
rem copy, checks dependencies and starts the app - nothing else is needed.
echo === Registering automatic start at logon ===
schtasks /create /f /tn "Local Attendance Payroll Tracker" /sc onlogon /rl limited /it /tr "\"%~dp0run.bat\""
if errorlevel 1 (
    echo [ERROR] Could not create the scheduled task. Try running this file as administrator.
) else (
    echo [ok] The app will start automatically each time you log on to Windows.
    echo      Tip: in Windows Settings ^> Accounts ^> Sign-in options, or with a saved password, the PC can
    echo      sign in automatically after a reboot so the server comes back without anyone present.
)
pause

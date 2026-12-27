@echo off
schtasks /delete /f /tn "Local Attendance Payroll Tracker"
echo Automatic start removed (if it existed).
pause

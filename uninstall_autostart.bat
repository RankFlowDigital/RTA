@echo off
rem Removes the RTA background service (and stops it). Same as RTA-Control.bat -> Remove.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\rta-control.ps1" -Action uninstall

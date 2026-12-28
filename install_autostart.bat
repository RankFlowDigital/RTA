@echo off
rem Installs RTA as a background service (Task Scheduler task "RTA Server"): starts when the PC starts, before
rem anyone signs in, without a window, and restarts the app if it stops. Same as RTA-Control.bat -> Install.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\rta-control.ps1" -Action install

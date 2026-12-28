@echo off
rem RTA background service: status, start, stop, restart, logs, install. Asks for administrator permission once.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service\rta-control.ps1" %*

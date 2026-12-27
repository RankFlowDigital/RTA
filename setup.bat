@echo off
rem setup.bat is kept for convenience: it runs the install/verify part of run.bat and exits.
rem run.bat now does this check automatically on every start, so setup.bat is optional.
call "%~dp0run.bat" setup

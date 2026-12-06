@echo off
setlocal
cd /d "%~dp0"
py -3 run.py
if errorlevel 1 (
    echo.
    echo StatTrack could not start. Check that Python 3.10 or newer is installed.
    pause
)

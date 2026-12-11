@echo off
title Smart Disk Cleaner
cd /d "%~dp0"
python smart_cleaner.py ui
if errorlevel 1 (
    echo.
    echo Smart Disk Cleaner exited with an error.
    pause
)

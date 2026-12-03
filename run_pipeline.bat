@echo off
cd /d "%~dp0"
title Bellhaven CRM Sync - pipeline run (read-only)
if not exist ".venv\Scripts\python.exe" (echo Run setup_windows.bat first.& pause & exit /b 1)
if not exist "data\logs" mkdir "data\logs"
echo Scraping the Bellhaven website and comparing it with the CRM (read-only) ...
".venv\Scripts\python.exe" -m bellhaven_sync run > "data\logs\last_run.txt" 2>&1
type "data\logs\last_run.txt"
echo.
pause

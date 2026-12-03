@echo off
cd /d "%~dp0"
title Bellhaven CRM Sync - tests
if not exist ".venv\Scripts\python.exe" (echo Run setup_windows.bat first.& pause & exit /b 1)
if not exist "data\logs" mkdir "data\logs"
".venv\Scripts\python.exe" -m pytest -v > "data\logs\tests.txt" 2>&1
type "data\logs\tests.txt"
pause

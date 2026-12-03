@echo off
cd /d "%~dp0"
title Bellhaven CRM Sync - review app (close this window to stop it)
if not exist ".venv\Scripts\python.exe" (echo Run setup_windows.bat first.& pause & exit /b 1)
echo Review app: http://localhost:8501  - keep this window open while reviewing.
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 6; Start-Process 'http://localhost:8501'"
".venv\Scripts\python.exe" -m streamlit run app.py --server.port 8501 --server.address localhost
pause

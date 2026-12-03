@echo off
setlocal
cd /d "%~dp0"
title Bellhaven CRM Sync - one-time setup
if not exist "data\logs" mkdir "data\logs"
set "LOG=%~dp0data\logs\setup.log"
echo Setup started %DATE% %TIME% > "%LOG%"
echo ============================================================
echo   Bellhaven CRM Sync - one-time setup (full log: data\logs\setup.log)
echo ============================================================

rem Prefer Anaconda's Python if present, otherwise whatever "python" is on PATH.
set "PY=python"
if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe"

if exist ".venv\Scripts\python.exe" goto have_venv
echo [1/5] Creating virtual environment (.venv) ...
"%PY%" -m venv .venv >> "%LOG%" 2>&1
if errorlevel 1 goto fail
:have_venv
set "VPY=%~dp0.venv\Scripts\python.exe"
"%VPY%" --version >> "%LOG%" 2>&1

echo [2/5] Installing dependencies (1-3 minutes) ...
"%VPY%" -m pip install --upgrade pip >> "%LOG%" 2>&1
"%VPY%" -m pip install -r requirements.txt >> "%LOG%" 2>&1
if errorlevel 1 goto fail

echo [3/5] Running the automated tests ...
"%VPY%" -m pytest -q >> "%LOG%" 2>&1
if errorlevel 1 goto fail_tests
echo       Tests passed.

rem The token is typed by you and written only to .env (git-ignored). It is never printed or logged.
if exist ".env" findstr /c:"replace-with-your-token" ".env" >nul 2>&1 && del ".env"
if exist ".env" goto check_token
echo.
echo [4/5] Paste your CRM API token (from your workspace page) and press Enter.
set "TOKEN="
set /p "TOKEN=Token: "
if not defined TOKEN goto fail_token
> ".env" echo CRM_API_TOKEN=%TOKEN%
set "TOKEN="
cls
echo Token saved to .env (git-ignored).
:check_token
echo [5/5] Checking the token against the CRM API (read-only) ...
"%VPY%" -c "from bellhaven_sync.config import load_settings as L; from bellhaven_sync.crm_client import CRMClient as C; s=L(); print('API check:', C(s.api_base, s.api_token, read_only=True).me().get('message'))" >> "%LOG%" 2>&1
if errorlevel 1 goto fail_token
echo       Token OK.
echo.
echo SETUP COMPLETE. Next: run_pipeline.bat, then start_review_app.bat
echo Setup completed OK %DATE% %TIME% >> "%LOG%"
pause
exit /b 0

:fail_tests
echo TESTS FAILED - see data\logs\setup.log
echo Setup FAILED at tests >> "%LOG%"
pause
exit /b 1

:fail_token
echo Token missing or rejected by the API. Run setup_windows.bat again.
echo Setup FAILED at token check >> "%LOG%"
if exist ".env" del ".env"
pause
exit /b 1

:fail
echo SETUP FAILED - see data\logs\setup.log
echo Setup FAILED >> "%LOG%"
pause
exit /b 1

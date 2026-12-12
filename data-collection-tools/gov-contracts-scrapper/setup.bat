@echo off
REM One-time setup: creates a private Python environment and installs everything.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)
%PY% --version || (echo Python 3.10+ is required: https://www.python.org/downloads/ & exit /b 1)
if not exist .venv %PY% -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
REM Camoufox: patched Firefox with anti-detection hardening (the default browser)
python -m camoufox fetch
REM Playwright's Firefox: used if Camoufox fails to launch
python -m playwright install firefox
REM Personal details file (excluded from git)
if not exist .env copy .env.example .env >nul
echo.
echo Setup done. Next:
echo   1. Open .env (notepad .env): SEC_CONTACT_NAME, SEC_CONTACT_EMAIL, the Alpaca keys,
echo      and optionally DATA_DIR and REPORTS_DIR (where data and reports are kept)
echo   2. Check the data folder:   run.bat status
echo   3. Test one source:         run.bat diagnose dow
echo   4. Run automatically:       schedule.bat    and    schedule.bat live

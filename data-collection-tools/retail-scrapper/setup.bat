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
REM Headless Firefox fallback, used if Camoufox fails to launch
python -m playwright install firefox
REM Camoufox: patched Firefox with anti-detection hardening (primary engine)
python -m camoufox fetch
REM Personal details file (excluded from git): fill in the SEC contact and Best Buy key
if not exist .env copy .env.example .env >nul
echo.
echo Setup done. Next:
echo   1. Open .env (notepad .env) and set SEC_CONTACT_NAME, SEC_CONTACT_EMAIL and BESTBUY_API_KEY
echo   2. Test one store:      run.bat diagnose amazon Logitech
echo   3. Run automatically:   schedule.bat

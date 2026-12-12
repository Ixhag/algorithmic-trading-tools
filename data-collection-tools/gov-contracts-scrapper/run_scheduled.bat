@echo off
REM Called by the scheduled tasks. Logs go to logs\ (the 60 newest of each kind are kept).
REM   run_scheduled.bat          daily collection:  universe, us, canada, sec, prices, report
REM   run_scheduled.bat live     Department of War same-day watcher (16:55 to 18:30 ET)
REM   run_scheduled.bat prices   overnight price backfill
cd /d "%~dp0"
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HHmm"') do set STAMP=%%i
if not exist logs mkdir logs
call .venv\Scripts\activate.bat
set KIND=run
set CMD=scheduled
if /i "%1"=="live" set KIND=live& set CMD=live
if /i "%1"=="prices" set KIND=prices& set CMD=prices --overnight
python -m gov_contracts_scrapper %CMD% > "logs\%KIND%_%STAMP%.log" 2>&1
REM Keep the 60 newest logs of this kind
for /f "skip=60 delims=" %%f in ('dir /b /o-d logs\%KIND%_*.log 2^>nul') do del "logs\%%f"

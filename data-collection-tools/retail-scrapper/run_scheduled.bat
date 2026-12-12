@echo off
REM Called by the scheduled task: collects data, and on the last day of the month writes
REM that month's report to ..\..\data\retail-scrapper\reports\monthly\ (and latest.md there). Logs go to logs\.
cd /d "%~dp0"
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HHmm"') do set STAMP=%%i
if not exist logs mkdir logs
call .venv\Scripts\activate.bat
python -m retail_scrapper scheduled > "logs\run_%STAMP%.log" 2>&1
REM Keep the 60 newest logs
for /f "skip=60 delims=" %%f in ('dir /b /o-d logs\run_*.log 2^>nul') do del "logs\%%f"

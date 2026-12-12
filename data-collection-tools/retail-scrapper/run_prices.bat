@echo off
REM Called by the "RetailScrapperPrices" scheduled task (schedule.bat prices): the overnight
REM stock price download, with its output kept in logs\prices_<time>.log (the 30 newest).
cd /d "%~dp0"
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HHmm"') do set STAMP=%%i
if not exist logs mkdir logs
call .venv\Scripts\activate.bat
python -m retail_scrapper prices --overnight > "logs\prices_%STAMP%.log" 2>&1
for /f "skip=30 delims=" %%f in ('dir /b /o-d logs\prices_*.log 2^>nul') do del "logs\%%f"

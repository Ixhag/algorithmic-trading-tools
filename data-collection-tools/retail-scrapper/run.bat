@echo off
REM Usage:  run.bat all | universe | collect | report | diagnose amazon Logitech
REM         run.bat collect --retailers amazon,walmart --tickers CRSR,HBB
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (echo Run setup.bat first. & exit /b 1)
call .venv\Scripts\activate.bat
python -m retail_scrapper %*

@echo off
REM Usage:  run.bat us | canada | live | universe | rematch | sec | prices | compact
REM         run.bat report | export | diagnose dow | scheduled | status | init-data
cd /d "%~dp0"
if not exist .venv\Scripts\activate.bat (echo Run setup.bat first. & exit /b 1)
call .venv\Scripts\activate.bat
python -m gov_contracts_scrapper %*

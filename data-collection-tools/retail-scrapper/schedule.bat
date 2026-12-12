@echo off
REM Registers the Windows scheduled task that runs everything on its own.
REM Usage:  schedule.bat           daily at 2:17 AM
REM         schedule.bat 03:41     daily at another time
REM         schedule.bat remove    delete the scheduled task
REM         schedule.bat prices    also download stock prices overnight (00:30 to 06:30) until the
REM                                1-minute bar history is complete;  schedule.bat prices remove
REM Collection runs daily; the report is written once a month (last day of the month).
REM If the computer is off at the scheduled time, the run starts as soon as it is back on.
cd /d "%~dp0"
set TASK=RetailScrapper
if /i "%1"=="prices" (
  if /i "%2"=="remove" (
    powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName 'RetailScrapperPrices' -Confirm:$false"
    exit /b
  )
  if not exist .venv\Scripts\activate.bat (echo Run setup.bat first. & exit /b 1)
  powershell -NoProfile -Command ^
    "$a = New-ScheduledTaskAction -Execute '%~dp0run_prices.bat' -WorkingDirectory '%~dp0';" ^
    "$t = New-ScheduledTaskTrigger -Daily -At '00:30';" ^
    "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 7) -MultipleInstances IgnoreNew;" ^
    "Register-ScheduledTask -TaskName 'RetailScrapperPrices' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
  if %errorlevel%==0 echo Scheduled "RetailScrapperPrices": stock prices nightly from 00:30 for up to 6 hours, logs in logs\prices_*.log. Remove: schedule.bat prices remove
  exit /b
)
if /i "%1"=="remove" (
  powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName '%TASK%' -Confirm:$false"
  exit /b
)
if not exist .venv\Scripts\activate.bat (echo Run setup.bat first. & exit /b 1)
set RUNAT=%1
if "%RUNAT%"=="" set RUNAT=02:17
powershell -NoProfile -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_scheduled.bat' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Daily -At '%RUNAT%';" ^
  "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 3) -MultipleInstances IgnoreNew;" ^
  "Register-ScheduledTask -TaskName '%TASK%' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if %errorlevel%==0 (
  echo.
  echo Scheduled "%TASK%": collects daily at %RUNAT%, writes the monthly report on the last day
  echo of each month to ..\..\data\retail-scrapper\reports. Missed runs start when the PC is back on.
  echo For a report any time:  run.bat report      To remove the schedule:  schedule.bat remove
)

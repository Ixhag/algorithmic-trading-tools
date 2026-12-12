@echo off
REM Registers the Windows scheduled tasks that run everything on their own.
REM Times are this computer's local time (Eastern, if the PC is on Toronto/New York time).
REM
REM   schedule.bat                daily collection at 18:41
REM   schedule.bat 19:15          daily collection at another time
REM   schedule.bat live           Department of War watcher, weekdays 16:55 (runs until 18:30)
REM   schedule.bat prices         optional overnight price backfill, daily 00:30 (until ~06:30)
REM   schedule.bat remove         delete the daily task
REM   schedule.bat remove live    delete the live task
REM   schedule.bat remove prices  delete the overnight price task
REM
REM If the computer is off at the scheduled time, the run starts as soon as it is back on.
REM A task never starts a second copy of itself while one is still running.
cd /d "%~dp0"
set TASK=GovContractsScrapper
set SETTINGS=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew

if /i "%1"=="remove" goto remove
if not exist .venv\Scripts\activate.bat (echo Run setup.bat first. & exit /b 1)
if /i "%1"=="live" goto live
if /i "%1"=="prices" goto prices

set RUNAT=%1
if "%RUNAT%"=="" set RUNAT=18:41
powershell -NoProfile -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_scheduled.bat' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Daily -At '%RUNAT%';" ^
  "$s = %SETTINGS% -ExecutionTimeLimit (New-TimeSpan -Hours 12);" ^
  "Register-ScheduledTask -TaskName '%TASK%' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if errorlevel 1 exit /b 1
echo.
echo Scheduled "%TASK%": daily at %RUNAT%. It updates the company lists when due, collects
echo U.S. and Canadian awards, SEC data and prices, then writes the reports to
echo ..\..\data\gov-contracts-scrapper\reports\us and \canada.
echo Missed runs start when the PC is back on.
echo To remove:  schedule.bat remove
exit /b 0

:live
powershell -NoProfile -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_scheduled.bat' -Argument 'live' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '16:55';" ^
  "$s = %SETTINGS% -ExecutionTimeLimit (New-TimeSpan -Hours 2);" ^
  "Register-ScheduledTask -TaskName '%TASK%Live' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if errorlevel 1 exit /b 1
echo.
echo Scheduled "%TASK%Live": weekdays at 16:55, watches the Department of War list until 18:30
echo and writes ...\data\gov-contracts-scrapper\reports\us\live\dow_DATE.md when the day's list appears.
echo To remove:  schedule.bat remove live
exit /b 0

:prices
powershell -NoProfile -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_scheduled.bat' -Argument 'prices' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Daily -At '00:30';" ^
  "$s = %SETTINGS% -ExecutionTimeLimit (New-TimeSpan -Hours 7);" ^
  "Register-ScheduledTask -TaskName '%TASK%Prices' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if errorlevel 1 exit /b 1
echo.
echo Scheduled "%TASK%Prices": daily at 00:30, downloads price history until about 06:30.
echo To remove:  schedule.bat remove prices
exit /b 0

:remove
set NAME=%TASK%
if /i "%2"=="live" set NAME=%TASK%Live
if /i "%2"=="prices" set NAME=%TASK%Prices
powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName '%NAME%' -Confirm:$false"
exit /b

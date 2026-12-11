@echo off
rem One-time setup: evening plan at 8:45 pm and morning orders at 9:25 am, every weekday.
rem If the PC is off or asleep at those times, the task runs as soon as it is back on.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries;" ^
  "$d = 'Monday','Tuesday','Wednesday','Thursday','Friday';" ^
  "Register-ScheduledTask -TaskName 'trader evening plan' -Action (New-ScheduledTaskAction -Execute '%~dp0run_trader_eod.bat' -WorkingDirectory '%~dp0') -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $d -At 20:45) -Settings $s -Force | Out-Null;" ^
  "Register-ScheduledTask -TaskName 'trader morning orders' -Action (New-ScheduledTaskAction -Execute '%~dp0run_trader_execute.bat' -WorkingDirectory '%~dp0') -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $d -At 09:25) -Settings $s -Force | Out-Null"
if errorlevel 1 (
  echo PowerShell setup failed, trying schtasks instead...
  schtasks /Create /TN "trader evening plan" /TR "\"%~dp0run_trader_eod.bat\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 20:45 /F
  schtasks /Create /TN "trader morning orders" /TR "\"%~dp0run_trader_execute.bat\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:25 /F
)
echo.
echo Done. Evening plan 8:45 pm, morning orders 9:25 am, weekdays.
echo Open output\trader\dashboard.html to see the system. To remove: uninstall_trader_schedule.bat
pause

@echo off
rem One-time setup: runs run_daily.bat every weekday at 8:30 pm.
rem If the PC is off or asleep at 8:30, it runs as soon as it's back on.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$a = New-ScheduledTaskAction -Execute '%~dp0run_daily.bat' -WorkingDirectory '%~dp0';" ^
  "$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 20:30;" ^
  "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries;" ^
  "Register-ScheduledTask -TaskName 'nse-carry daily screen' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
if errorlevel 1 (
  echo PowerShell setup failed, trying schtasks instead...
  schtasks /Create /TN "nse-carry daily screen" /TR "\"%~dp0run_daily.bat\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 20:30 /F
)
echo.
echo Done. The screen will run every weekday at 8:30 pm.
echo Open output\latest.html for the newest report. To remove it, run uninstall_schedule.bat.
pause

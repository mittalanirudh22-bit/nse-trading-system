@echo off
rem Runs the carry screen and appends the output to output\daily_log.txt.
rem Scheduled by install_schedule.bat; you can also double-click it any time after 7 pm.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist output mkdir output
echo. >> output\daily_log.txt
echo ===== %date% %time% ===== >> output\daily_log.txt
".venv\Scripts\python.exe" -m carry screen >> output\daily_log.txt 2>&1

@echo off
rem Evening step of the trading system: screen, rank, plan tomorrow's orders, update the dashboard.
rem Scheduled by install_trader_schedule.bat (weekdays 8:45 pm). Safe to double-click any time after 7 pm.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist output\trader mkdir output\trader
echo. >> output\trader\log.txt
echo ===== EOD %date% %time% ===== >> output\trader\log.txt
".venv\Scripts\python.exe" -m trader eod >> output\trader\log.txt 2>&1

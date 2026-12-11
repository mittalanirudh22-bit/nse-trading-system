@echo off
rem Morning step: places the orders planned last evening.
rem PAPER unless trader.toml has mode = "live" AND auto_confirm_live = true (--auto checks both).
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist output\trader mkdir output\trader
echo. >> output\trader\log.txt
echo ===== EXECUTE %date% %time% ===== >> output\trader\log.txt
".venv\Scripts\python.exe" -m trader execute --auto >> output\trader\log.txt 2>&1

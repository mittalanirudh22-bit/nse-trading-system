@echo off
schtasks /Delete /TN "trader evening plan" /F
schtasks /Delete /TN "trader morning orders" /F
pause

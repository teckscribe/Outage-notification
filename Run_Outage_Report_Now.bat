@echo off
title Asianet - Run CRM Pending Outages Report Now
echo ========================================================
echo Executing 4-Hour CRM Outages Report Cycle...
echo ========================================================
python main.py --run-outage-now
pause

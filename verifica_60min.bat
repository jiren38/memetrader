@echo off
cd /d "%~dp0"
python -m memetrader verify --minutes 60
pause

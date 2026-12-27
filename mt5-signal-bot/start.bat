@echo off
rem Starts the bot and restarts it if it stops. Close this window to stop it.
title MT5 signal bot
cd /d "%~dp0"
:loop
.venv\Scripts\python.exe -m hermes_bot
echo.
echo The bot stopped. Restarting in 15 seconds...
timeout /t 15
goto loop

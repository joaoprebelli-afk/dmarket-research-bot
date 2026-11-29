@echo off
rem Double-click to start the DMarket research bot (read-only, no trading). Close the window or press Ctrl+C to stop.
cd /d "%~dp0"
".venv\Scripts\python.exe" -E -s bot.py %*
pause

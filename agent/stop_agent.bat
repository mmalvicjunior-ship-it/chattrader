@echo off
echo Stopping Chattrader MT5 Local Agent window...
taskkill /FI "WINDOWTITLE eq Chattrader MT5 Local Agent" /T
if errorlevel 1 (
  echo No agent window was found. You can also press Ctrl+C inside the agent window.
)
pause

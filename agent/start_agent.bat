@echo off
title Chattrader MT5 Local Agent
cd /d "%~dp0"
if not exist ".env" (
  echo Missing agent\.env. Copy agent\.env.example to agent\.env and set MT5_AGENT_TOKEN first.
  pause
  exit /b 1
)
echo Starting Chattrader local MT5 agent. Keep the MetaTrader 5 terminal running and logged in.
echo Press Ctrl+C or run stop_agent.bat to stop the agent.
python mt5_local_agent.py --check
if errorlevel 1 (
  echo Local terminal check failed. Fix MetaTrader 5 / MetaTrader5 package before starting.
  pause
  exit /b 1
)
python mt5_local_agent.py
pause

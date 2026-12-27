@echo off
title Chattrader MT5 Local Agent
cd /d "%~dp0"
if not exist ".env" (
  echo Missing agent\.env. Copy agent\.env.example to agent\.env and set MT5_AGENT_TOKEN first.
  pause
  exit /b 1
)

REM MetaQuotes' official MetaTrader5 wheel supports 64-bit Python 3.11-3.13.
REM Pick the first interpreter that can actually import the 64-bit package.
set "AGENT_PY="
for %%V in (3.13 3.12 3.11) do (
  if not defined AGENT_PY (
    py -%%V -c "import struct, MetaTrader5; assert struct.calcsize('P') == 8" >nul 2>nul
    if not errorlevel 1 set "AGENT_PY=py -%%V"
  )
)
if not defined AGENT_PY (
  for %%P in (
    "%LOCALAPPDATA%\Python\pythoncore-3.13-64\python.exe"
    "%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"
    "%LOCALAPPDATA%\Python\pythoncore-3.11-64\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "C:\Program Files\Python313\python.exe"
    "C:\Program Files\Python312\python.exe"
    "C:\Program Files\Python311\python.exe"
  ) do (
    if not defined AGENT_PY if exist %%P (
      %%P -c "import struct, MetaTrader5; assert struct.calcsize('P') == 8" >nul 2>nul
      if not errorlevel 1 set "AGENT_PY=%%P"
    )
  )
)
if not defined AGENT_PY (
  python -c "import struct, MetaTrader5; assert struct.calcsize('P') == 8" >nul 2>nul
  if not errorlevel 1 set "AGENT_PY=python"
)
if not defined AGENT_PY (
  echo No 64-bit Python 3.11-3.13 with the official MetaTrader5 package was found.
  echo Install 64-bit Python 3.12, then run in this folder:
  echo   python -m pip install -r requirements.txt
  echo Python 3.15 is not supported by MetaQuotes' MetaTrader5 wheel.
  pause
  exit /b 1
)

echo Using Python interpreter: %AGENT_PY%
echo Starting Chattrader local MT5 agent. Keep the MetaTrader 5 terminal running and logged in.
echo Press Ctrl+C or run stop_agent.bat to stop the agent.
%AGENT_PY% mt5_local_agent.py --check
if errorlevel 1 (
  echo Local terminal check failed. Log in to your DEMO account in MetaTrader 5 before starting.
  pause
  exit /b 1
)
%AGENT_PY% mt5_local_agent.py
pause

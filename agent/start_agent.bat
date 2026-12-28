@echo off
setlocal
title Chattrader MT5 Local Agent
cd /d "%~dp0"

set "PAUSE_ON_EXIT=1"
if "%~1"=="--select-python" set "PAUSE_ON_EXIT=0"

if not exist ".env" (
  echo Missing agent\.env. Copy agent\.env.example to agent\.env and set MT5_AGENT_TOKEN first.
  if "%PAUSE_ON_EXIT%"=="1" pause
  exit /b 1
)

REM MetaQuotes' official MetaTrader5 wheel supports 64-bit Python 3.11-3.13.
REM Prefer Python 3.12, then 3.11, then 3.13.
REM A candidate is accepted ONLY if:
REM   * the interpreter actually exists on disk (not a Store/WindowsApps stub)
REM   * its own version_info matches the requested major.minor
REM   * it is 64-bit and can import MetaTrader5
REM   * it exits with exact exit code 0 (the Windows Python install manager can
REM     return a negative exit code like -1610612730 which passes "if not errorlevel 1").
set "AGENT_PY_EXE="
set "AGENT_PY_ARGS="
set "AGENT_PY_DISPLAY="

for %%V in (3.12 3.11 3.13) do (
  if not defined AGENT_PY_EXE (
    call py -%%V -c "import os, struct, sys, MetaTrader5; assert sys.version_info[:2] == (3, int('%%V'.split('.')[1])) and sys.version_info[0] == 3; assert struct.calcsize('P') == 8; assert sys.executable and os.path.isfile(sys.executable) and 'WindowsApps' not in sys.executable" >nul 2>&1 && (
      set "AGENT_PY_EXE=py"
      set "AGENT_PY_ARGS=-%%V"
      set "AGENT_PY_DISPLAY=py -%%V"
    )
  )
)

if not defined AGENT_PY_EXE (
  for %%P in (
    "%LOCALAPPDATA%\Python\pythoncore-3.12-64\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "C:\Program Files\Python312\python.exe"
    "%LOCALAPPDATA%\Python\pythoncore-3.11-64\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "C:\Program Files\Python311\python.exe"
    "%LOCALAPPDATA%\Python\pythoncore-3.13-64\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "C:\Program Files\Python313\python.exe"
  ) do (
    if not defined AGENT_PY_EXE if exist "%%~P" (
      "%%~P" -c "import os, struct, sys, MetaTrader5; assert sys.version_info[0] == 3 and sys.version_info[1] in (11, 12, 13); assert struct.calcsize('P') == 8; assert sys.executable and os.path.isfile(sys.executable) and 'WindowsApps' not in sys.executable" >nul 2>&1 && (
        set "AGENT_PY_EXE=%%~P"
        set "AGENT_PY_ARGS="
        set "AGENT_PY_DISPLAY=%%~P"
      )
    )
  )
)

if not defined AGENT_PY_EXE (
  call python -c "import os, struct, sys, MetaTrader5; assert sys.version_info[0] == 3 and sys.version_info[1] in (11, 12, 13); assert struct.calcsize('P') == 8; assert sys.executable and os.path.isfile(sys.executable) and 'WindowsApps' not in sys.executable" >nul 2>&1 && (
    set "AGENT_PY_EXE=python"
    set "AGENT_PY_ARGS="
    set "AGENT_PY_DISPLAY=python (from PATH)"
  )
)

if not defined AGENT_PY_EXE (
  echo No 64-bit Python 3.11-3.13 with the official MetaTrader5 package was found.
  echo Install 64-bit Python 3.12 and then run in this folder:
  echo   py -3.12 -m pip install -r requirements.txt
  echo Python 3.15 is not supported by MetaQuotes' MetaTrader5 wheel.
  echo This launcher never installs Python or packages automatically.
  if "%PAUSE_ON_EXIT%"=="1" pause
  exit /b 1
)

echo Selected Python interpreter: %AGENT_PY_DISPLAY%
call "%AGENT_PY_EXE%" %AGENT_PY_ARGS% -c "import sys; print('Resolved executable:', sys.executable); print('Python version:', sys.version.split()[0])"

if "%PAUSE_ON_EXIT%"=="0" exit /b 0

echo Starting Chattrader local MT5 agent. Keep the MetaTrader 5 terminal running and logged in.
echo Press Ctrl+C or run stop_agent.bat to stop the agent.
call "%AGENT_PY_EXE%" %AGENT_PY_ARGS% mt5_local_agent.py --check
if not "%errorlevel%"=="0" (
  echo Local terminal check failed. Log in to your DEMO account in MetaTrader 5 before starting.
  if "%PAUSE_ON_EXIT%"=="1" pause
  exit /b 1
)
call "%AGENT_PY_EXE%" %AGENT_PY_ARGS% mt5_local_agent.py
if "%PAUSE_ON_EXIT%"=="1" pause
exit /b 0

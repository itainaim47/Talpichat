@echo off
chcp 65001 >nul
cd /d "%~dp0"
title TalpiChat bridge
echo === TalpiChat bridge: Telegram ^<-^> relay ^<-^> Copilot ===

rem --- 1. Python + packages
set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" --version >nul 2>&1 || (echo Python not found. Install Python 3 and run again. & pause & exit /b 1)
echo [1/3] Python packages...
"%PY%" -m pip install -q --disable-pip-version-check -r requirements.txt || (echo pip install failed - check the network. & pause & exit /b 1)

rem --- 2. devtunnel = fixed public address (one-time install + login)
set "DT=%LOCALAPPDATA%\Microsoft\WinGet\Links\devtunnel.exe"
where devtunnel >nul 2>&1 && set "DT=devtunnel"
if /i not "%DT%"=="devtunnel" if not exist "%DT%" (
  echo [2/3] Installing devtunnel ^(Microsoft^)...
  winget install -e --id Microsoft.devtunnel --accept-source-agreements --accept-package-agreements
)
if /i "%DT%"=="devtunnel" goto login
if not exist "%DT%" (
  echo devtunnel could not be installed - the bridge will use cloudflared ^(address changes every run^).
  goto run
)
:login
"%DT%" user show 2>nul | findstr /i /c:"Logged in as" >nul
if errorlevel 1 (
  echo [2/3] Sign in to devtunnel with your WORK Microsoft account ^(once^)...
  "%DT%" user login
)

rem --- 3. run the bridge (queue + Telegram bot + tunnel + self-check)
:run
echo [3/3] Starting relay.py ...
"%PY%" relay.py --replace
echo.
echo The bridge stopped. Close this window or press a key to exit.
pause >nul

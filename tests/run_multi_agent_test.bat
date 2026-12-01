@echo off
chcp 65001 >nul
cd /d "%~dp0.."
set "PY=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
echo Load-balancing test with fake agents. Does not touch the real queue, Telegram or Copilot.
"%PY%" tests\multi_agent_test.py
pause

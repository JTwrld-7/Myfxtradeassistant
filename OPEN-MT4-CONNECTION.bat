@echo off
cd /d "%~dp0backend"
if not exist ".venv\Scripts\python.exe" (
  echo Start the dashboard and set up its Python environment first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B -m uvicorn mt4_listener:app --host 127.0.0.1 --port 80 --no-access-log
if errorlevel 1 pause

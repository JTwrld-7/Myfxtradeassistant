@echo off
cd /d "%~dp0backend"
set MYFX_LOCAL_RECOVERY=1
set DEMO_EXECUTION_ENABLED=false
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv
  if errorlevel 1 goto fail
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto fail
start "MYFX RECOVERY BUILD 4" cmd /k ".venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 18765"
".venv\Scripts\python.exe" wait_recovery.py
if errorlevel 1 goto fail
start "" "http://127.0.0.1:18765/dashboard.html?build=4"
exit /b 0
:fail
echo Recovery startup failed. Send a screenshot of this window and the server window.
pause

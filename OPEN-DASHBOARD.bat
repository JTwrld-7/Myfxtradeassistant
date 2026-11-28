@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0backend\run_api_windows.ps1" -OpenDashboard
if errorlevel 1 pause

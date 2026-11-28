$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path ".env.bridge")) { throw "Missing backend\.env.bridge. Run .\setup_bridge_windows.ps1 first." }
& ".\.venv-bridge\Scripts\python.exe" bridge_agent.py

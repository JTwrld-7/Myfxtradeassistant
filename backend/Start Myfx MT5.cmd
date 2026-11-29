@echo off
setlocal
cd /d "%~dp0"
title Myfx MT5 Connector
if not exist ".env.bridge" (
    echo Extract the whole Myfx ZIP, then open this file in the extracted folder.
    goto finish
)
if not exist ".venv\Scripts\python.exe" (
    echo Setting up Myfx for the first time...
    if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -m venv .venv
    ) else (
        py -3.13 -m venv .venv
    )
    if errorlevel 1 (
        echo Install 64-bit Python 3.13 and its Windows launcher, then open this file again.
        echo Windows install command: winget install --id Python.Python.3.13 --exact
        goto finish
    )
)
".venv\Scripts\python.exe" -c "import MetaTrader5, dotenv" >nul 2>nul
if errorlevel 1 (
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check MetaTrader5 python-dotenv
    if errorlevel 1 (
        echo Setup could not download the MT5 components. Check your internet and try again.
        goto finish
    )
)
echo Open MetaTrader 5 and sign in to your demo account. Keep this window open.
".venv\Scripts\python.exe" -B -u bridge_agent.py
:finish
pause

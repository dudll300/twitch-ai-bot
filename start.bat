@echo off
setlocal
cd /d "%~dp0"
set "BOT_ENV=.venv"
if exist "%BOT_ENV%\Scripts\python.exe" (
    "%BOT_ENV%\Scripts\python.exe" -c "import sys; raise SystemExit(0 if (3,10) <= sys.version_info[:2] else 1)" >nul 2>nul
    if errorlevel 1 set "BOT_ENV=.venv-console"
)
if not exist "%BOT_ENV%\Scripts\python.exe" (
    where py >nul 2>nul
    if not errorlevel 1 (
        for %%V in (3.12 3.11 3.13 3.10) do (
            if not exist "%BOT_ENV%\Scripts\python.exe" (
                py -%%V -c "import sys" >nul 2>nul && py -%%V -m venv %BOT_ENV%
            )
        )
        if not exist "%BOT_ENV%\Scripts\python.exe" (
            py -3 -m venv %BOT_ENV%
        )
    ) else (
        python -m venv %BOT_ENV%
    )
    if errorlevel 1 goto failed
)
"%BOT_ENV%\Scripts\python.exe" -c "import sys; raise SystemExit(0 if (3,10) <= sys.version_info[:2] else 1)" >nul 2>nul
if errorlevel 1 (
    echo Incompatible Python environment %BOT_ENV%. Install Python 3.12 and check this environment.
    goto failed
)
"%BOT_ENV%\Scripts\python.exe" -c "import websockets; from importlib.metadata import version; raise SystemExit(0 if version('websockets') == '15.0.1' else 1)" >nul 2>nul
if errorlevel 1 (
    "%BOT_ENV%\Scripts\python.exe" -m pip install -r requirements-bot.txt
    if errorlevel 1 goto failed
)
"%BOT_ENV%\Scripts\python.exe" start.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo Could not start Twitch AI Bot. Press any key to close.
pause >nul
exit /b 1

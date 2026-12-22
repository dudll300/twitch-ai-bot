@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>nul
    if not errorlevel 1 (
        for %%V in (3.12 3.11 3.13 3.10) do (
            if not exist ".venv\Scripts\python.exe" (
                py -%%V -c "import sys" >nul 2>nul && py -%%V -m venv .venv
            )
        )
        if not exist ".venv\Scripts\python.exe" (
            py -3 -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info[:2] < (3, 14) else 1)" >nul 2>nul
            if not errorlevel 1 (
                py -3 -m venv .venv
            ) else (
                echo Compatible Python 3.10-3.13 is required for PySide6 6.8.3.
                goto failed
            )
        )
    ) else (
        python -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info[:2] < (3, 14) else 1)" >nul 2>nul
        if errorlevel 1 (
            echo Compatible Python 3.10-3.13 is required for PySide6 6.8.3.
            goto failed
        )
        python -m venv .venv
    )
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import PySide6, websockets" >nul 2>nul
if errorlevel 1 (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" app.py
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo Could not start TwitchAIBot GUI. Press any key to close.
pause >nul
exit /b 1

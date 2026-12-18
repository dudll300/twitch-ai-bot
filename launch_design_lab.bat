@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" launch_design_lab.py
) else (
    python launch_design_lab.py
)
if errorlevel 1 pause
endlocal

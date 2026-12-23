@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Running scripts\setup_win.bat first...
    call "scripts\setup_win.bat"
    if errorlevel 1 (
        echo Setup failed. Exiting.
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"
set GST_DEBUG=1
set PYTHONUNBUFFERED=1
python main.py %*
if errorlevel 1 (
    echo.
    echo QCue exited with error code %errorlevel%.
    pause
)

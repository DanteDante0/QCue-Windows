@echo off
setlocal
cd /d "%~dp0\.."

echo === Configuring QCue on Windows ===
set "PY_CMD="

where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys" >nul 2>nul
        if not errorlevel 1 set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo Error: Python 3.12+ is required. Install it from https://www.python.org/downloads/ and re-run.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment with %PY_CMD%...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo Error: Failed to create virtual environment.
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
if errorlevel 1 exit /b 1
pip install -r requirements.txt
if errorlevel 1 (
    echo Error: Failed to install dependencies from requirements.txt.
    pause
    exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo.
    echo Note: FFmpeg was not found on PATH.
    echo Install FFmpeg for audio waveform decoding and video transcoding:
    echo   winget install Gyan.FFmpeg
)

echo === Windows Setup Complete. Double-click "Start QCue Windows.bat" to launch QCue ===
pause

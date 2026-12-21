@echo off
setlocal
cd /d "%~dp0desktop_bridge"

set "BRIDGE_PYTHON="
py -3.14 --version >nul 2>&1
if not errorlevel 1 (
    set "BRIDGE_PYTHON=py -3.14"
) else if exist "%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe" (
    set "BRIDGE_PYTHON=%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe"
)

if not defined BRIDGE_PYTHON (
    echo Python 3.14 was not found. Install Python 3.14 and enable the Python launcher.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating the CarthagoEye bridge environment...
    if "%BRIDGE_PYTHON%"=="py -3.14" (
        py -3.14 -m venv .venv
    ) else (
        "%BRIDGE_PYTHON%" -m venv .venv
    )
    if errorlevel 1 (
        echo Could not create the Python environment.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import numpy, rasterio, win32com.client" >nul 2>&1
if errorlevel 1 (
    echo Installing pinned desktop bridge dependencies...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Dependency installation failed. Review the error above.
        pause
        exit /b 1
    )
)

echo Starting CarthagoEye Desktop Bridge at http://127.0.0.1:8765
echo Keep this window open while using the silent Surfer / SNAP / QGIS subsurface runners.
".venv\Scripts\python.exe" bridge_server.py
if errorlevel 1 (
    echo The desktop bridge stopped with an error.
    pause
)

endlocal

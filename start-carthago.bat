@echo off
setlocal
cd /d "%~dp0"

if not exist "docker-compose.yml" (
    echo ERROR: docker-compose.yml was not found in the project folder.
    pause
    exit /b 1
)

if exist ".env" (
    docker compose up -d
) else (
    echo WARNING: .env was not found; using local-only values from .env.example.
    docker compose --env-file .env.example up -d
)

if errorlevel 1 (
    echo ERROR: CarthagoEye could not be started. Check Docker Desktop and the Compose output.
    pause
    exit /b 1
)

timeout /t 4 /nobreak >nul
start "" "http://localhost:15173"
exit /b 0

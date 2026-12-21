@echo off
setlocal
cd /d "%~dp0"

if not exist "docker-compose.yml" (
    echo ERROR: docker-compose.yml was not found in the project folder.
    pause
    exit /b 1
)

if exist ".env" (
    docker compose down
) else (
    docker compose --env-file .env.example down
)

if errorlevel 1 (
    echo ERROR: CarthagoEye could not be stopped. Check Docker Desktop and the Compose output.
    pause
    exit /b 1
)

echo CarthagoEye containers are stopped. The PostGIS data volume is preserved.
exit /b 0

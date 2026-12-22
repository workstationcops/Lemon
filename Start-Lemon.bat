@echo off
setlocal
cd /d "%~dp0"

echo Starting Lemon D2C Tax ^& Books OS. Your browser will open when it is ready.

where uv >nul 2>&1
if %ERRORLEVEL%==0 (
    uv run lemon %*
    goto :done
)

if exist ".venv\Scripts\lemon.exe" (
    ".venv\Scripts\lemon.exe" %*
    goto :done
)

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m src.cli %*
    goto :done
)

echo Could not find 'uv' or a local .venv environment.
echo Install uv (https://docs.astral.sh/uv/) and run: uv sync
pause
exit /b 1

:done
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo Lemon exited with code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)
endlocal

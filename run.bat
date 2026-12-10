@echo off
setlocal
cd /d "%~dp0"
echo Starting pet task manager from: %CD%
py -3 app.py
if errorlevel 1 (
    echo.
    echo Application exited with an error. See the traceback above.
    pause
)
endlocal
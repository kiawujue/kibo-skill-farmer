@echo off
setlocal
cd /d "%~dp0"
echo Starting pet task manager from: %CD%
if exist ".venv\Scripts\python.exe" (
    echo Using project virtual environment: %CD%\.venv
    ".venv\Scripts\python.exe" app.py
) else (
    echo [??] ??? .venv????? Python?
    py -3 app.py
)
if errorlevel 1 (
    echo.
    echo Application exited with an error. See the traceback above.
    pause
)
endlocal
@echo off
setlocal
cd /d "%~dp0"

echo ========================================
echo Pet Task Manager - Dependency Setup
echo ========================================
echo.

where py >nul 2>nul
if errorlevel 1 goto :python_missing

if not exist ".venv\Scripts\python.exe" (
echo [1/2] Creating project virtual environment...
    py -3.11 -m venv .venv
    if errorlevel 1 (
        echo Python 3.11 was not found. Trying default Python 3...
        py -3 -m venv .venv
        if errorlevel 1 goto :failed
    )
) else (
echo [1/2] Existing .venv found.
)

echo.
echo [2/2] Installing CnOCR GPU and project dependencies...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check "cnocr[ort-gpu]" -r requirements.txt
if errorlevel 1 goto :failed

echo.
echo Setup completed successfully. Start the app with run.bat.
goto :done

:python_missing
echo ERROR: Python Launcher "py" was not found.
echo Install Python 3.11 from python.org, then run this setup again.
goto :failed

:failed
echo.
echo Setup failed. Review the messages above.
echo Press any key to close this window...
pause >nul
endlocal
exit /b 1

:done
echo.
echo Press any key to close this window...
pause >nul
endlocal
@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Creating the Python environment. This runs once.
  py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo Python was not found. Install Python 3.12 or newer, then run this file again.
    pause
    exit /b 1
  )
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt || (pause & exit /b 1)
)
if "%DESK_PORT%"=="" set DESK_PORT=8765
start "" /b cmd /c "timeout /t 3 /nobreak >nul & start "" http://127.0.0.1:%DESK_PORT%"
echo Desk is starting at http://127.0.0.1:%DESK_PORT%  (close this window to stop)
".venv\Scripts\python.exe" -m uvicorn desk.app:app --host 127.0.0.1 --port %DESK_PORT% --no-access-log
pause

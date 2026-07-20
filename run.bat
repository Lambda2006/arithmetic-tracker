@echo off
setlocal
REM Arithmetic Tracker - one-command start (Windows)
cd /d "%~dp0"

if not exist ".env" copy ".env.example" ".env" >nul

findstr /r "^ANTHROPIC_API_KEY=." .env >nul
if errorlevel 1 (
  echo.
  echo  Open .env and paste your ANTHROPIC_API_KEY after the = sign, then run again.
  echo.
  pause
  exit /b
)

REM Find a Python launcher (py preferred, then python)
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY ( python --version >nul 2>&1 && set "PY=python" )
if not defined PY (
  echo.
  echo  Python was not found. Install Python 3.11 from https://python.org
  echo  (tick "Add python.exe to PATH"), then run this again.
  echo.
  pause
  exit /b
)

if not exist ".venv" (
  echo Creating virtual environment...
  %PY% -m venv .venv
)
call ".venv\Scripts\activate.bat"

echo Installing dependencies (first run only, may take a minute)...
python -m pip install -q -r requirements.txt

echo.
echo  Arithmetic Tracker running - open  http://127.0.0.1:8000
echo  Keep this window open. Press Ctrl+C to stop.
echo.
python server.py

echo.
echo  Server stopped.
pause

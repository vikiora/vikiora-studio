@echo off
REM One-click start for Windows. First run creates the virtual environment.
cd /d "%~dp0"

if not exist ".env" (
  echo .env not found. Copying .env.example to .env - please open .env, fill it in, then run this again.
  copy ".env.example" ".env" >nul
  notepad ".env"
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  python -m venv .venv || (echo Python 3.10+ is required. Install it from python.org & pause & exit /b 1)
  call .venv\Scripts\python -m pip install --upgrade pip
  call .venv\Scripts\python -m pip install -r requirements.txt || (echo Install failed & pause & exit /b 1)
  call .venv\Scripts\python -m playwright install chromium
)

REM NOTE: set Windows Settings > Power > "Sleep: Never" while plugged in, or jobs pause when the PC sleeps.

call .venv\Scripts\python run.py init
call .venv\Scripts\python run.py start
pause

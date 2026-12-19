@echo off
REM Runs the bot on your Windows PC in polling mode.
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv
  call .venv\Scripts\activate
  pip install -r requirements.txt
) else (
  call .venv\Scripts\activate
)
if not exist .env (
  copy .env.example .env
  echo Fill in .env first, then run this file again.
  notepad .env
  exit /b
)
set BOT_MODE=polling
python -m bot
pause

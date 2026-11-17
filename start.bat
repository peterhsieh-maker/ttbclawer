@echo off
rem Double-click to start the web server and the Cloudflare tunnel.
rem (This file is kept ASCII-only on purpose: cmd.exe reads .bat files in the
rem  system code page, so Chinese text here would show up garbled.)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment not found: .venv\Scripts\python.exe
  echo See README.md for how to create it.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" service.py start
echo.
pause

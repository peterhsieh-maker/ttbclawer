@echo off
rem Double-click to stop the web server. The Cloudflare tunnel is left running
rem so the public URL stays the same. (ASCII-only on purpose, see start.bat.)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment not found: .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" service.py stop
echo.
pause

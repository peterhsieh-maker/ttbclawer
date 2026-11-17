@echo off
rem Double-click to see whether the web server and the tunnel are running,
rem and what the public URL is. (ASCII-only on purpose, see start.bat.)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python environment not found: .venv\Scripts\python.exe
  pause
  exit /b 1
)
".venv\Scripts\python.exe" service.py status
echo.
pause

@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python 3.12 was not found on PATH. Install Python or open a terminal where "python --version" works.
  pause
  exit /b 9009
)
python -m terra_feed.launcher %*
exit /b %ERRORLEVEL%

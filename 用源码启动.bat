@echo off
setlocal
rem ---------------------------------------------------------------
rem  Start from the latest source (includes all fixes).
rem  Use this instead of the packaged .exe while developing.
rem  ASCII only + CRLF on purpose (see the other .bat for why).
rem ---------------------------------------------------------------

cd /d "%~dp0src"
if not exist "run_gui.py" (
  echo [ERROR] run_gui.py not found in %CD%
  pause
  exit /b 1
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw run_gui.py
) else (
  python run_gui.py
)
endlocal

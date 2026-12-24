@echo off
setlocal
rem ---------------------------------------------------------------
rem  Linux image toolkit launcher.
rem  ASCII only + CRLF on purpose: cmd.exe reads .bat as ANSI and
rem  requires CRLF line endings. A UTF-8 file with LF endings makes
rem  cmd mis-parse the if/else blocks (garbled "not recognized" errors).
rem ---------------------------------------------------------------

if exist "%~dp0Linux image toolkit.exe" (
  start "" "%~dp0Linux image toolkit.exe"
  exit /b 0
)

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

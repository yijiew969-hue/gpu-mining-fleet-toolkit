@echo off
setlocal
cd /d "%~dp0"
rem ---------------------------------------------------------------
rem  Local miner monitor (LAN collector).
rem  ASCII only + CRLF on purpose:
rem    cmd.exe reads .bat as ANSI and requires CRLF line endings.
rem    A UTF-8 file with Chinese comments gets garbled and the whole
rem    script breaks ("'xxx' is not recognized as a command").
rem ---------------------------------------------------------------

set "PY=C:\Users\<Win用户>\AppData\Local\Programs\Python\Python310\python.exe"
if not exist "%PY%" set "PY=python"

if not exist "minermon.py" (
  echo [ERROR] minermon.py not found in %CD%
  pause
  exit /b 1
)

echo Starting miner monitor ...
echo   Miner agent report URL: http://^<this-pc-ip^>:8788
echo     (configure this on each miner; it is NOT a web page)
echo   Close this window to stop the collector.
echo   NOTE: if a collector is already running, this second copy
echo         exits with code 1 on purpose (single-instance guard).
echo.

"%PY%" minermon.py

echo.
echo [monitor exited with code %errorlevel%]
pause
endlocal

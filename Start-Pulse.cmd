@echo off
setlocal
cd /d "%~dp0"
set "PULSE_BIND=127.0.0.1"
set "PULSE_PORT=18967"
py -3 -B -c "import flask,cryptography,waitress,urllib3,lmfpd"
if errorlevel 1 (
  echo Install requirements.txt with Python 3.12 first.
  pause
  exit /b 1
)
echo Pulse - http://127.0.0.1:18967/
py -3 -B launch.py
if errorlevel 1 pause

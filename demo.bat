@echo off
REM Fictional holdings on port 8733, in a separate folder. Real holdings are never read or changed.
cd /d "%~dp0"
set "STOCKMONITOR_DEMO=1"
set "STOCKMONITOR_PORT=8733"
set "STOCKMONITOR_STATE_DIR=%TEMP%\StockMonitor-demo"
if exist "%USERPROFILE%\anaconda3\python.exe" (set "DEMO_PYTHON=%USERPROFILE%\anaconda3\python.exe") else (set "DEMO_PYTHON=python")
"%DEMO_PYTHON%" scripts\demo.py
if errorlevel 1 exit /b 1
call "%~dp0start.bat"

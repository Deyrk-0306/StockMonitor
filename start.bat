@echo off
title StockMonitor
cd /d "%~dp0"
if not defined STOCKMONITOR_PORT set "STOCKMONITOR_PORT=8732"

echo ===============================
echo   StockMonitor
echo ===============================
echo.

REM -- Prefer the project-tested Anaconda runtime, then PATH --
if exist "%USERPROFILE%\anaconda3\python.exe" (
  set "PYTHON=%USERPROFILE%\anaconda3\python.exe"
) else (
  where python >nul 2>nul
  if not errorlevel 1 (
    set "PYTHON=python"
  ) else (
    where python3 >nul 2>nul
    if not errorlevel 1 (
      set "PYTHON=python3"
    ) else (
      echo [FAIL] Python not found
      if not "%STOCKMONITOR_NO_PAUSE%"=="1" pause
      exit /b 1
    )
  )
)

REM -- Step 1: Fetch latest prices --
echo [1/3] Fetching stock prices...
if "%STOCKMONITOR_SKIP_FETCH%"=="1" goto fetchdone
if not exist research.sqlite3 (
  echo First run: downloading public Taiwan market data, about 1 minute...
  "%PYTHON%" fetch_data.py --research-all
)
"%PYTHON%" fetch_data.py
if %errorlevel% neq 0 (
    echo [WARN] Price fetch had issues, continuing with cached data...
)
:fetchdone

REM -- Step 2: Start Live API Server --
echo [2/3] Starting local API Server (127.0.0.1:%STOCKMONITOR_PORT%)...
powershell -NoProfile -Command "try{$r=Invoke-RestMethod -Uri ('http://127.0.0.1:'+ $env:STOCKMONITOR_PORT +'/api/health') -TimeoutSec 2;$expected=(Resolve-Path '.').Path;if($r.status -eq 'ok' -and $r.app -eq 'StockMonitor' -and $r.api_version -eq 15 -and [IO.Path]::GetFullPath([string]$r.project_root) -eq $expected){exit 0}else{exit 2}}catch{try{$c=New-Object Net.Sockets.TcpClient;$c.Connect('127.0.0.1',[int]$env:STOCKMONITOR_PORT);$c.Close();exit 2}catch{exit 1}}" >nul 2>nul
set "SERVER_CHECK=%errorlevel%"
if %SERVER_CHECK% geq 2 (
  echo [FAIL] Port %STOCKMONITOR_PORT% is running an older or different server.
  echo Close the previous StockMonitor window/server, then run start.bat again.
  if not "%STOCKMONITOR_NO_PAUSE%"=="1" pause
  exit /b 1
)
if %SERVER_CHECK% equ 1 (
  start "" /b "%PYTHON%" scripts\api_server.py
) else (
  echo Existing StockMonitor server detected; reusing it.
)

REM Wait for the selected port (max 10s)
echo Waiting for server...
set WAIT_SEC=0
:waitloop
if %WAIT_SEC% geq 10 (
  echo [FAIL] Server not ready within 10 seconds. Dashboard was not opened.
  if not "%STOCKMONITOR_NO_PAUSE%"=="1" pause
  exit /b 1
)
powershell -NoProfile -Command "try{$r=Invoke-RestMethod -Uri ('http://127.0.0.1:'+ $env:STOCKMONITOR_PORT +'/api/health') -TimeoutSec 2;$expected=(Resolve-Path '.').Path;if($r.status -eq 'ok' -and $r.app -eq 'StockMonitor' -and $r.api_version -eq 15 -and [IO.Path]::GetFullPath([string]$r.project_root) -eq $expected){exit 0}else{exit 1}}catch{exit 1}" >nul 2>nul
if not errorlevel 1 goto opennow
timeout /t 1 /nobreak >nul
set /a WAIT_SEC+=1
goto waitloop
:opennow

REM -- Step 3: Open dashboard via HTTP (avoid file:// CORS issues) --
echo [3/3] Opening dashboard...
if not "%STOCKMONITOR_NO_BROWSER%"=="1" start "" "http://127.0.0.1:%STOCKMONITOR_PORT%"

echo.
echo ===============================
echo   StockMonitor is running!
echo.
echo   Dashboard: http://127.0.0.1:%STOCKMONITOR_PORT%
echo   API:       http://localhost:%STOCKMONITOR_PORT%/api/quote
echo ===============================
echo.
echo Keep this window open while using StockMonitor.
echo Press any key to close it when finished.
if "%STOCKMONITOR_NO_PAUSE%"=="1" exit /b 0
pause >nul

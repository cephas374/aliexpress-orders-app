@echo off
setlocal
cd /d "%~dp0"

if not exist ".env" (
  echo No .env found. Running first-time setup...
  py -3.12 configure.py
  echo.
)

if not exist "data\aliexpress.sqlite" (
  echo Creating empty SQLite database...
  py -3.12 reset_db.py
  if errorlevel 1 (
    echo reset_db.py failed.
    pause
    exit /b 1
  )
  echo.
  echo DB is empty. Scrape orders first:
  echo   scrape_orders.bat
  echo   or: py -3.12 scrape_orders.py
  echo.
  echo Wipe once only if needed:  py -3.12 reset_db.py
  echo.
)

echo Starting app at http://0.0.0.0:5055
echo Local:   http://127.0.0.1:5055
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /c:"IPv4 Address"') do (
  for /f "tokens=*" %%b in ("%%a") do set "IP=%%b"
)
echo Network: http://%IP%:5055
echo.
echo If other devices cannot connect, run as Admin once:
echo   open_firewall_5055.bat
echo.
py -3.12 app.py
pause

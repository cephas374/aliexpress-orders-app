@echo off
setlocal
cd /d "%~dp0"

echo.
echo  AliExpress SLOW order scraper
echo  - DEFAULT: past 30 days only (stops when older orders appear)
echo  - Full list:  scrape_orders.bat --all
echo  - Custom days: scrape_orders.bat --days 14
echo  - Does NOT wipe the DB (append / update)
echo  - Pictures: F:\PROJECT STUFF\ALIEXPRESS\images\orders\
echo.
echo  Wipe once only (if needed):
echo    py -3.12 reset_db.py
echo.

echo Starting scraper (browser will open - log in if asked)...
py -3.12 scrape_orders.py %*
if errorlevel 1 (
  echo.
  echo If Playwright is missing:
  echo   py -3.12 -m pip install playwright beautifulsoup4
  echo   py -3.12 -m playwright install chromium
  pause
  exit /b 1
)

echo.
echo Done. Start the app with:  py -3.12 app.py
pause

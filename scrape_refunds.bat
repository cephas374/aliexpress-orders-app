@echo off
setlocal
cd /d "%~dp0"

echo.
echo  AliExpress refunds scraper
echo  - DEFAULT: past 30 days only (stops when older refunds appear)
echo  - Full list:  scrape_refunds.bat --all
echo  - Custom days: scrape_refunds.bat --days 14
echo  - Manual login in Chrome by default (most reliable)
echo  - Reuses shared browser profile after first login
echo  - Writes refunds into data\aliexpress.sqlite
echo  - Does NOT wipe orders
echo.
echo  Optional:
echo    scrape_refunds.bat --auto-login     fill .env email/password
echo    scrape_refunds.bat --timeout 1200   wait longer for CAPTCHA
echo.

py -3.12 scrape_refunds.py %*
if errorlevel 1 (
  echo.
  echo Login tips:
  echo   1. Leave the Chrome window open and finish Sign-in + CAPTCHA yourself
  echo   2. Re-run without flags once cookies are saved
  echo   3. Optional: py -3.12 scrape_refunds.py --auto-login
  echo.
  pause
  exit /b 1
)

echo.
echo Done. Open app Refunds tab:  start.bat
pause

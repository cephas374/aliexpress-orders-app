@echo off
setlocal
cd /d "%~dp0"

echo.
echo  Enrich item pictures from ORDER DETAIL page
echo  Class: .order-detail-item-content-img
echo  Saves to: F:\PROJECT STUFF\ALIEXPRESS\images\orders\
echo.
echo  Default: skip orders already enriched; open Chrome (manual login if needed)
echo.
echo  Examples:
echo    enrich_order_images.bat --max-orders 10
echo    enrich_order_images.bat --order-id 8212805324454408
echo    enrich_order_images.bat --all
echo.

py -3.12 enrich_order_images.py %*
if errorlevel 1 (
  echo Failed.
  pause
  exit /b 1
)
echo.
echo Done. Restart start.bat to see pictures.
pause

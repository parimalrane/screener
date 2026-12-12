@echo off
if "%~1"=="" goto :usage
python "%~dp0review_stock.py" %*
exit /b %ERRORLEVEL%

:usage
echo Usage: oi.bat ^<TICKER1,TICKER2,...^> [MM-DD-YYYY]
echo Example: oi.bat ANT,AMZN,NVDA
echo          oi.bat ANT,AMZN 12-08-2026
exit /b 1

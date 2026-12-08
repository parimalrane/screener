@echo off
if "%~1"=="" goto :usage
if "%~2"=="" goto :latest
python "%~dp0review_stock.py" "%~1" --date "%~2"
exit /b %ERRORLEVEL%

:latest
python "%~dp0review_stock.py" "%~1"
exit /b %ERRORLEVEL%

:usage
echo Usage: review.bat ^<TICKER^> [MM-DD-YYYY]
echo Example: review.bat ANT
echo          review.bat ANT 12-08-2026
exit /b 1

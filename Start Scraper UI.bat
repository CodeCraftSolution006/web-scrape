@echo off
cd /d "%~dp0"
echo Starting Web Scraper Studio UI...
python app.py
if errorlevel 1 (
    echo.
    echo Failed to start UI. Make sure Python and dependencies are installed:
    echo   pip install -r requirements.txt
    echo   playwright install chromium
    pause
)

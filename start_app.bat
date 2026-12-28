@echo off
title Knowledge Distiller
cd /d "%~dp0"
echo Starting Knowledge Distiller...
echo Your browser will open automatically. Keep this window open while using it.
echo.
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Virtual environment .venv not found in "%~dp0"
    echo Please run:
    echo   python -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m streamlit run app.py --server.port 8502
if errorlevel 1 (
    echo.
    echo [ERROR] App exited with an error. Check the messages above.
    pause
)

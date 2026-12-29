@echo off
title NOVATRIX DIGITAL - JARVIS ^& LISA PC v3.0 (MAYA HUD)
color 0B
echo =========================================================
echo   NOVATRIX DIGITAL - JARVIS ^& LISA PC v3.0
echo   MAYA HUD ^| Neural Voice ^| WhatsApp ^& Chrome Auto
echo =========================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python nahi mila! https://python.org se Python 3.11+ install karo.
    pause
    exit /b 1
)

echo [1/2] Installing / checking required packages...
python -m pip install -q -r requirements.txt

echo [2/2] Starting JARVIS ^& LISA HUD at http://127.0.0.1:5055 ...
python server.py
pause

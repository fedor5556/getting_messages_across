@echo off
cd /d "%~dp0"
set "PYTHON_CMD=%~dp0venv\Scripts\python.exe"

if not exist venv\Scripts\python.exe (
    echo [INFO] venv missing - creating it...
    python -m venv venv || py -m venv venv
)

echo Installing requirements...
"%PYTHON_CMD%" -m pip install -r requirements.txt || (echo [FATAL] pip failed & pause & exit /b 1)

:: The bot writes its own rotating UTF-8 log (logs\main.log) from inside
:: Python (src\log_tee.py). NEVER pipe/Tee/redirect output into that file here -
:: a second writer locks it (see TELEGRAM_BOT_NOTE.md in GEMINI_PROJECTS root).
echo Starting Application...
"%PYTHON_CMD%" -u src\main.py
pause

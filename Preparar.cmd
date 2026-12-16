@echo off
cd /d "%~dp0"
py -3 -m venv .venv
if errorlevel 1 (echo Instale Python 3.11+ de 64 bits & pause & exit /b 1)
.venv\Scripts\python.exe -m pip install --upgrade pip
if errorlevel 1 (pause & exit /b 1)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (pause & exit /b 1)
.venv\Scripts\python.exe -m camoufox fetch
if errorlevel 1 (pause & exit /b 1)
echo Preparacion completa
pause

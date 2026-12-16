@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (echo Ejecute Preparar.cmd primero & pause & exit /b 1)
if "%BOT_SQL_CONNECTION_STRING%"=="" if not exist .env (echo Configure .env primero & pause & exit /b 1)
.venv\Scripts\python.exe bot.py
pause

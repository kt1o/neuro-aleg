@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
:loop
.venv\Scripts\python bot.py
echo Бот упал или остановлен. Перезапуск через 10 сек (Ctrl+C чтобы выйти)...
timeout /t 10
goto loop

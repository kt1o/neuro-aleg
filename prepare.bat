@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set /p EXPORT="Перетащи сюда папку экспорта Telegram и нажми Enter: "
.venv\Scripts\python prepare_style.py %EXPORT%
pause

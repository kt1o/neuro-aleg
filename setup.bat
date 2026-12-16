@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Установка ===
python -m venv .venv || (echo Нужен Python 3.10+ с галочкой Add to PATH & pause & exit /b)
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\pip install -r requirements.txt
if not exist .env copy .env.example .env >nul
echo.
echo Готово. Сейчас откроется .env — впиши ключи и сохрани.
notepad .env
pause

@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "stellaris_mod_manager.py" (
    echo [ОШИБКА] Файл stellaris_mod_manager.py не найден рядом с Запуск.bat!
    if exist "stellaris_mod_manager.py.txt" (
        echo Найден stellaris_mod_manager.py.txt — уберите .txt в конце имени.
    )
    pause
    exit /b 1
)

py -3 -c "import tkinter" >nul 2>&1
if not errorlevel 1 (
    py -3 "stellaris_mod_manager.py"
    goto :after_run
)

python -c "import tkinter" >nul 2>&1
if not errorlevel 1 (
    python "stellaris_mod_manager.py"
    goto :after_run
)

echo [ОШИБКА] Python 3 или встроенный модуль tkinter не найден.
python --version
pause
exit /b 1

:after_run
if errorlevel 1 (
    echo.
    echo Программа завершилась с ошибкой. Скопируйте текст выше.
    pause
)
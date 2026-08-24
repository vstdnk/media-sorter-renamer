@echo off
rem Запуск оконного приложения без консоли.
cd /d "%~dp0"
if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" "media_gui.py" %*
) else (
    start "" pythonw "media_gui.py" %*
)

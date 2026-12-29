@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "Nivelar voz" ".venv\Scripts\pythonw.exe" "%~dp0voice_ride_app.py" %*
    exit /b
)
py -3.11 "%~dp0voice_ride_app.py" %*
if errorlevel 1 (
    echo Consulta a instalacao da janela no README.
    pause
)

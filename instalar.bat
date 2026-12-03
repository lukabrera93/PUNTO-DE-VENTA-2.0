@echo off
cd /d "%~dp0"
echo Creando entorno e instalando (solo la primera vez)...
py -3 -m venv venv
if errorlevel 1 (
  echo No se encontro Python. Instalalo desde python.org y marca "Add Python to PATH".
  pause
  exit /b 1
)
venv\Scripts\python -m pip install --upgrade pip
venv\Scripts\python -m pip install -r requirements.txt
echo.
echo Listo. Usa iniciar.bat para abrir el sistema.
pause

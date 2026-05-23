@echo off
cd /d "%~dp0"

echo.
echo ====================================================
echo   Sistema de Inventario - Naka Outdoors
echo ====================================================
echo   Iniciando... por favor espera.
echo ====================================================
echo.

:: Matar proceso anterior si quedo colgado en el puerto 5000
for /f "tokens=5" %%a in ('netstat -aon 2^>nul ^| find ":5000 "') do taskkill /f /pid %%a 2>nul

:: Iniciar servidor en ventana separada
start "Inventario Naka - Servidor" python app.py

:: Esperar que arranque
timeout /t 5 /nobreak >nul

:: Abrir navegador
start "" "http://localhost:5000"

echo   Servidor en marcha. No cierres la ventana del servidor.
echo   Para cerrar el sistema, cerra la ventana negra del servidor.
echo.

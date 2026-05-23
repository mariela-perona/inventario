@echo off
:: Backup automatico de la base de datos - Naka Outdoors Inventario
:: Copiar a la carpeta backups\ con fecha y hora en el nombre

set FECHA=%date:~6,4%-%date:~3,2%-%date:~0,2%
set HORA=%time:~0,2%-%time:~3,2%
set HORA=%HORA: =0%
set DESTINO=%~dp0backups
set ARCHIVO=inventario_%FECHA%_%HORA%.db

if not exist "%DESTINO%" mkdir "%DESTINO%"
copy "%~dp0inventario.db" "%DESTINO%\%ARCHIVO%" >nul

:: Eliminar backups con mas de 30 dias
forfiles /p "%DESTINO%" /m "*.db" /d -30 /c "cmd /c del @path" 2>nul

echo [%FECHA% %HORA%] Backup guardado: %ARCHIVO% >> "%~dp0backups\backup.log"

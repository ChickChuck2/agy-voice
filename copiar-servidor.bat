@echo off
chcp 65001 >nul
echo ===================================================
echo   Copiando AGY-Voice para o Servidor CasaOS...
echo   Destino: \\linux\root\DATA\AppData\agy-voice
echo ===================================================

set "ORIGEM=%~dp0"
if "%ORIGEM:~-1%"=="\" set "ORIGEM=%ORIGEM:~0,-1%"
set "DESTINO=\\linux\root\DATA\AppData\agy-voice"

robocopy "%ORIGEM%" "%DESTINO%" /E /XD ".git" "__pycache__" ".venv" "venv" "node_modules" ".vscode" ".idea" "logs" "data" /XF "copiar-servidor.bat" "*.pyc" "*.log" "*.pid"

if %ERRORLEVEL% LSS 8 (
    echo.
    echo [SUCESSO] Todos os arquivos foram copiados para %DESTINO%!
    echo Para atualizar o container no CasaOS:
    echo   ssh carlos@linux "cd /DATA/AppData/agy-voice && echo 1905 | sudo -S docker compose up -d --build"
) else (
    echo.
    echo [ERRO] Ocorreu algum problema durante a copia. Codigo: %ERRORLEVEL%
)

pause

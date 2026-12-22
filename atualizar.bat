@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" goto sem_venv
"venv\Scripts\python.exe" -m pip install -U -r requirements.txt
echo.
echo Pronto! Feche a janela "Baixar Musicas - servidor" (na barra de tarefas) e abra o iniciar.bat de novo.
echo.
pause
exit /b 0

:sem_venv
echo Abra o iniciar.bat primeiro.
pause
exit /b 1

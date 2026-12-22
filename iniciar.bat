@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
title Baixar Musicas

if exist "venv\.pronto" goto servidor

echo ==============================================
echo  Primeira execucao: instalando. Aguarde...
echo ==============================================
where py >nul 2>nul
if errorlevel 1 goto tenta_python
py -3 -m venv venv
goto venv_criado
:tenta_python
python -m venv venv
:venv_criado
if not exist "venv\Scripts\python.exe" goto sem_python

"venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto falha_pip
echo ok> "venv\.pronto"
goto servidor

:sem_python
echo.
echo Nao encontrei o Python. Instale o Python 3 em https://www.python.org/downloads/
echo Na instalacao, marque a opcao "Add python.exe to PATH". Depois abra este arquivo de novo.
echo.
pause
exit /b 1

:falha_pip
echo.
echo Falha ao instalar as dependencias. Verifique a internet e tente de novo.
echo.
pause
exit /b 1

:servidor
"venv\Scripts\python.exe" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('127.0.0.1',5000))==0 else 1)"
if not errorlevel 1 goto abrir
start "Baixar Musicas - servidor" /min "venv\Scripts\python.exe" app.py

set /a tentativas=0
:espera
"venv\Scripts\python.exe" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('127.0.0.1',5000))==0 else 1)"
if not errorlevel 1 goto abrir
set /a tentativas+=1
if %tentativas% GEQ 40 goto falhou
ping -n 2 127.0.0.1 >nul
goto espera

:abrir
start "" "http://127.0.0.1:5000"
exit /b 0

:falhou
echo.
echo O servidor nao iniciou. Veja o arquivo baixador.log nesta pasta.
echo.
pause
exit /b 1

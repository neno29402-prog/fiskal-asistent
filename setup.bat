@echo off
setlocal EnableDelayedExpansion
title Fiskal Asistent - instalacija
cd /d "%~dp0"
set LOG=%~dp0setup.log
echo ==== %DATE% %TIME% ==== > "%LOG%"

call :say "============================================================"
call :say "  Fiskal Asistent - instalacija  (log: setup.log)"
call :say "============================================================"

REM Ucitaj svjezi PATH iz registra (programi instalirani u ovoj sesiji)
call :refreshpath

REM ---------- 1. Programi ----------
set NEED_DOCKER_RESTART=0
call :ensure docker  Docker.DockerDesktop "Docker Desktop" docker
call :ensure node    OpenJS.NodeJS.LTS    "Node.js LTS"     node
call :ensure ollama  Ollama.Ollama        "Ollama"          ollama
call :findpython
if not defined PY (
  call :say "[1/6] Instaliram Python 3.12..."
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements --silent >> "%LOG%" 2>&1
  call :refreshpath
  call :findpython
)
if not defined PY (call :fail "Python nije pronaden ni nakon instalacije." & exit /b 1)
call :say "      Python: %PY%"

if "%NEED_DOCKER_RESTART%"=="1" (
  call :say ""
  call :say "Docker Desktop je upravo instaliran: RESTARTAJ racunalo,"
  call :say "pokreni Docker Desktop, pricekaj 'Engine running' i ponovno pokreni setup.bat"
  pause & exit /b 0
)

REM ---------- 2. Baza ----------
call :say ""
call :say "[2/6] Pokrecem bazu (PostgreSQL + pgvector)..."
set /a TRIES=0
:waitdocker
docker info >nul 2>&1
if errorlevel 1 (
  set /a TRIES+=1
  if !TRIES!==1 call :say "      Cekam Docker Desktop (pokreni ga ako nije pokrenut)..."
  if !TRIES! GEQ 60 (call :fail "Docker ne radi. Pokreni Docker Desktop i pricekaj 'Engine running'." & exit /b 1)
  timeout /t 3 >nul
  goto waitdocker
)
docker compose up -d db >> "%LOG%" 2>&1 || (call :fail "docker compose up nije uspio (vidi setup.log)" & exit /b 1)
set /a TRIES=0
:waitdb
docker exec fiskal-db pg_isready -U fiskal -d fiskal >nul 2>&1
if errorlevel 1 (
  set /a TRIES+=1
  if !TRIES! GEQ 40 (call :fail "Baza se nije pokrenula." & exit /b 1)
  timeout /t 2 >nul
  goto waitdb
)
call :say "      Baza radi."

REM ---------- 3. AI modeli ----------
call :say ""
call :say "[3/6] AI modeli (prvi put ~5 GB, potrajat ce)..."
ollama list >nul 2>&1 || (start "" ollama serve & timeout /t 5 >nul)
ollama pull nomic-embed-text || (call :fail "ollama pull nomic-embed-text" & exit /b 1)
ollama pull qwen2.5:7b       || (call :fail "ollama pull qwen2.5:7b" & exit /b 1)
call :say "      Modeli spremni."

REM ---------- 4. Python ----------
call :say ""
call :say "[4/6] Python okruzenje..."
if not exist rag\.venv\Scripts\python.exe (
  %PY% -m venv rag\.venv >> "%LOG%" 2>&1 || (call :fail "venv nije uspio" & exit /b 1)
)
rag\.venv\Scripts\python.exe -m pip install --upgrade pip -q >> "%LOG%" 2>&1
rag\.venv\Scripts\python.exe -m pip install -r rag\requirements.txt >> "%LOG%" 2>&1 || (call :fail "pip install nije uspio (vidi setup.log)" & exit /b 1)
if not exist rag\.env copy .env.example rag\.env >nul
call :say "      Python paketi instalirani."

REM ---------- 5. Node ----------
call :say ""
call :say "[5/6] Node.js paketi..."
pushd gateway
call npm install --no-fund --no-audit >> "%LOG%" 2>&1 || (popd & call :fail "npm install nije uspio (vidi setup.log)" & exit /b 1)
popd
call :say "      Node paketi instalirani."

REM ---------- 6. Uvoz dokumenata ----------
call :say ""
call :say "[6/6] Uvoz dokumenata..."
set HASDOCS=0
for %%F in (docs\*.pdf docs\*.txt docs\*.md) do set HASDOCS=1
if "%HASDOCS%"=="0" (
  call :say "      Mapa docs je prazna - stavi PDF-ove u docs\ i pokreni import.bat"
) else (
  pushd rag
  .venv\Scripts\python.exe ingest.py ..\docs
  popd
)

call :say ""
call :say "============================================================"
call :say "  GOTOVO. Pokreni aplikaciju s:  start.bat"
call :say "============================================================"
pause
exit /b 0


REM ================= pomocne funkcije =================
:say
echo %~1
echo %~1>> "%LOG%"
exit /b 0

:fail
echo.
echo [GRESKA] %~1
echo [GRESKA] %~1>> "%LOG%"
pause
exit /b 1

:ensure
REM %1 naredba, %2 winget id, %3 ime, %4 naredba za provjeru
where %1 >nul 2>&1
if not errorlevel 1 (call :say "[1/6] %~3 - vec instaliran" & exit /b 0)
call :say "[1/6] Instaliram %~3..."
winget install -e --id %2 --accept-source-agreements --accept-package-agreements --silent >> "%LOG%" 2>&1
call :refreshpath
where %1 >nul 2>&1
if not errorlevel 1 (call :say "      %~3 instaliran." & exit /b 0)
if /i "%1"=="docker" (set NEED_DOCKER_RESTART=1 & exit /b 0)
call :say "      [UPOZORENJE] %~3 nije vidljiv nakon instalacije (vidi setup.log)"
exit /b 0

:findpython
set PY=
for %%C in ("py -3.12" "py -3" "python") do (
  if not defined PY (
    %%~C -c "import sys; assert sys.version_info>=(3,10)" >nul 2>&1 && set "PY=%%~C"
  )
)
exit /b 0

:refreshpath
for /f "usebackq tokens=2,*" %%A in (`reg query "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Environment" /v Path 2^>nul`) do set "SYSPATH=%%B"
for /f "usebackq tokens=2,*" %%A in (`reg query "HKCU\Environment" /v Path 2^>nul`) do set "USRPATH=%%B"
call set "PATH=%SYSPATH%;%USRPATH%;%PATH%"
exit /b 0

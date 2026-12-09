@echo off
title Fiskal Asistent
cd /d "%~dp0"

REM --- ugasi stare procese koji drze portove 8000 (RAG API) i 3000 (gateway) ---
for %%P in (8000 3000) do (
  for /f "tokens=5" %%I in ('netstat -ano ^| findstr /r /c:":%%P .*LISTENING"') do (
    echo Gasim stari proces na portu %%P (PID %%I^)
    taskkill /PID %%I /T /F >nul 2>&1
  )
)
timeout /t 2 >nul

docker info >nul 2>&1
if errorlevel 1 (
  echo Docker ne radi - pokreni Docker Desktop i ponovi.
  pause & exit /b 1
)
docker compose up -d db

ollama list >nul 2>&1
if errorlevel 1 start "" ollama serve

start "Fiskal RAG API :8000" cmd /k "cd /d %~dp0rag && call .venv\Scripts\activate.bat && uvicorn app:app --port 8000"
start "Fiskal Gateway :3000" cmd /k "cd /d %~dp0gateway && npm run dev"

echo Pokrecem... preglednik se otvara za 10 sekundi.
timeout /t 10 >nul
start http://localhost:3000

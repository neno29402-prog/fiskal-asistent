@echo off
REM Pokrece sve testove (Python + TypeScript provjera) i sprema rezultat u testovi.log.
title Fiskal Asistent - testovi
cd /d "%~dp0"
set LOG=%~dp0testovi.log
echo ==== %DATE% %TIME% ==== > "%LOG%"

echo [1/3] Instaliram pakete za testove...
rag\.venv\Scripts\python.exe -m pip install -q -r rag\requirements-dev.txt >> "%LOG%" 2>&1

echo [2/3] Python testovi (pytest)...
echo ==== pytest ==== >> "%LOG%"
rag\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider >> "%LOG%" 2>&1
set PY=%ERRORLEVEL%

echo [3/3] TypeScript provjera gatewaya...
echo ==== typecheck ==== >> "%LOG%"
pushd gateway
call npm run typecheck >> "%LOG%" 2>&1
set TS=%ERRORLEVEL%
popd

if "%PY%%TS%"=="00" (
  echo REZULTAT: SVE PROSLO >> "%LOG%"
  echo.
  echo SVE PROSLO.
) else (
  echo REZULTAT: NESTO JE PALO ^(pytest=%PY% typecheck=%TS%^) >> "%LOG%"
  echo.
  echo Nesto je palo - napisi Claudeu "gotovo", procitat ce testovi.log.
)
pause

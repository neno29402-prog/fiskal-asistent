@echo off
title Fiskal Asistent - uvoz dokumenata
cd /d "%~dp0rag"
call .venv\Scripts\activate.bat
python ingest.py ..\docs %*
pause

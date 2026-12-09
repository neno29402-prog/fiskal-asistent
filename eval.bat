@echo off
title Fiskal Asistent - evaluacija
cd /d "%~dp0rag"
echo RAG API mora raditi (start.bat). Traje oko 3 minute zbog limita besplatnog API-ja.
echo.
.venv\Scripts\python.exe eval.py %*
echo.
echo Izvjestaj: rag\evals\report.md
pause

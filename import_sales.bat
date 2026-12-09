@echo off
title Fiskal Asistent - uvoz prodaje
cd /d "%~dp0rag"
if "%~1"=="" (
  echo Nije zadana datoteka - radim primjer prodaje kafica za 3 mjeseca...
  .venv\Scripts\python.exe sales.py sample
  .venv\Scripts\python.exe sales.py import ..\data\prodaja_primjer.csv
) else (
  .venv\Scripts\python.exe sales.py import "%~f1"
)
echo.
echo Savjet: svoj CSV iz kase mozes povuci misem na import_sales.bat
pause

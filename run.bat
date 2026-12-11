@echo off
chcp 65001 >nul
title myAISky Backend
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

echo [myAISky] Starting backend: backend.main:app
echo [myAISky] Open http://127.0.0.1:8000/
"%PY%" -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

pause

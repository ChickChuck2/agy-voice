@echo off
title Antigravity Voice Control + Remote Cloud Sync (100%% Debug Logs)
cd /d "%~dp0"
echo ============================================================================
echo   ANTIGRAVITY VOICE ASSISTANT - LOCAL SERVICE + VERCEL/CASAOS CLOUD SYNC
echo ============================================================================
echo.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" service\main.py %*
) else (
    python service\main.py %*
)
pause

@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File ".\scripts\finish-login-repair.ps1"
if errorlevel 1 (
  pause
  exit /b 1
)
call ".\START-PDA.bat"

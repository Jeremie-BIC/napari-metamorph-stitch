@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\napari.exe" (
  echo Lance d'abord install.ps1
  pause
  exit /b 1
)
start "" ".venv\Scripts\napari.exe"

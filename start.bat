@echo off
setlocal
cd /d "%~dp0"
set "OVM_PYTHON=python"
if exist ".venv\Scripts\python.exe" (
    set "OVM_PYTHON=.venv\Scripts\python.exe"
) else if exist ".dev-deps\PySide6\__init__.py" (
    set "PYTHONPATH=%CD%\.dev-deps;%PYTHONPATH%"
)
"%OVM_PYTHON%" -m vault_manager %* gui
if errorlevel 1 pause

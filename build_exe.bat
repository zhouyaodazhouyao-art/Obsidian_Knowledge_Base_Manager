@echo off
setlocal
cd /d "%~dp0"
set "OVM_PYTHON=python"
if exist ".venv\Scripts\python.exe" (
    set "OVM_PYTHON=.venv\Scripts\python.exe"
) else if exist ".dev-deps\PyInstaller\__init__.py" (
    set "PYTHONPATH=%CD%\.dev-deps;%PYTHONPATH%"
)
set "PYINSTALLER_CONFIG_DIR=%CD%\build\pyinstaller-cache"
"%OVM_PYTHON%" -m PyInstaller --noconfirm --onedir --windowed --name ObsidianVaultManager --specpath build --paths "%CD%" launch_gui.py
if errorlevel 1 exit /b 1
echo Built dist\ObsidianVaultManager\ObsidianVaultManager.exe

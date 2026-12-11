@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   OpenXTerm - Open-Source Server Monitor + SSH + SFTP
echo ============================================================

set "PYCMD="
where python >nul 2>nul
if not errorlevel 1 (
    python -c "import paramiko" >nul 2>nul
    if not errorlevel 1 (
        set "PYCMD=python"
        goto :run
    )
)

where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import paramiko" >nul 2>nul
    if not errorlevel 1 (
        set "PYCMD=py -3"
        goto :run
    )
)

where python >nul 2>nul
if not errorlevel 1 (
    set "PYCMD=python"
    goto :install_deps
)

where py >nul 2>nul
if not errorlevel 1 (
    set "PYCMD=py -3"
    goto :install_deps
)

echo [ERROR] Python 3 not found.
echo Please install Python 3.8+ from https://www.python.org/downloads/
echo Remember to check "Add Python to PATH" during installation.
pause
exit /b 1

:install_deps
echo [INFO] Installing SSH/SFTP dependencies: paramiko, pywinpty...
%PYCMD% -m pip install -r requirements.txt

:run
%PYCMD% openxterm.py %*
if errorlevel 1 pause
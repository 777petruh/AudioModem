@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo  Building standalone AudioModemPC.exe
echo ============================================

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY=py -3"
) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
        set "PY=python"
    ) else (
        echo Python not found. Install Python 3.10+ and add it to PATH.
        pause
        exit /b 1
    )
)

%PY% -m pip install --upgrade pyinstaller numpy sounddevice
if not %errorlevel%==0 goto :fail

%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name AudioModemPC pc_modem.py
if not %errorlevel%==0 goto :fail

if not exist "dist\AudioModemPC.exe" goto :fail

echo.
echo Done: dist\AudioModemPC.exe
pause
exit /b 0

:fail
echo.
echo Build failed.
pause
exit /b 1

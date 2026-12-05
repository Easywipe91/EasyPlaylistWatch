@echo off
setlocal
cd /d "%~dp0"
REM Baut EasyPlaylistWatch.exe (benoetigt Python 3.10+ von python.org)

REM Python suchen: zuerst den Starter "py" (immer dabei), dann "python"
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY (
    python --version >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo.
    echo FEHLER: Python wurde nicht gefunden.
    echo  - Python von https://www.python.org installieren
    echo    ^(beim Installieren "Add python.exe to PATH" anhaken^)
    echo  - danach dieses Fenster schliessen und die Datei neu starten
    echo.
    pause
    exit /b 1
)
echo Verwende: %PY%
%PY% --version

%PY% -m pip install --upgrade pyinstaller truststore pystray pillow
if errorlevel 1 (
    echo.
    echo FEHLER: Pakete konnten nicht installiert werden ^(Internet/Firmen-Proxy?^).
    pause
    exit /b 1
)

%PY% -m PyInstaller --onefile --noconsole --name EasyPlaylistWatch EasyPlaylistWatch.py
if errorlevel 1 (
    echo.
    echo FEHLER: Bauen fehlgeschlagen - siehe Meldungen oben.
    pause
    exit /b 1
)

if exist "dist\EasyPlaylistWatch.exe" (
    echo.
    echo Fertig: dist\EasyPlaylistWatch.exe
) else (
    echo.
    echo FEHLER: dist\EasyPlaylistWatch.exe wurde nicht erstellt.
)
pause

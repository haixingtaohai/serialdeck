@echo off
rem ============================================================
rem  SerialDeck - USB serial secondary-screen dashboard, GUI control panel
rem  Double-click to run. Quit the vendor app first (the COM port is exclusive).
rem ============================================================
setlocal
cd /d "%~dp0"

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "serialdeck_gui.py"
) else (
    python "serialdeck_gui.py"
    pause
)

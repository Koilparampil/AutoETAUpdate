@echo off
setlocal
rem AutoETAUpdate launcher. Double-click it: a file picker opens for the CSV file, the plan is shown
rem and nothing is written until you answer y. From a Command Prompt you can also pass the file and
rem options:   scripts\auto_eta_update.bat C:\path\eta_updates.csv --dry-run
rem (the program runs in the AutoETAUpdate folder: give the file with its full path).
rem
rem ONE settings file: if the eta tool (ETAutomationsAPI) is used on this PC, AutoETAUpdate must read
rem ITS .env file - never a copy of it. When the two folders sit side by side (...\ETAutomationsAPI and
rem ...\AutoETAUpdate) that file is found by itself. Otherwise remove "rem" from the next line and put
rem in the real path:
rem set "AUTO_ETA_ENV_FILE=C:\path\to\ETAutomationsAPI\.env"

cd /d "%~dp0\.."
set "AUTO_ETA_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "AUTO_ETA_PYTHON=.venv\Scripts\python.exe"
"%AUTO_ETA_PYTHON%" -m auto_eta_update %*

@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Create the Python environment first. See README.md.
    pause
    exit /b 1
)
if not exist "config.toml" copy "config.example.toml" "config.toml" >nul
".venv\Scripts\python.exe" -X utf8 -m galpet.main %*
set "GALPET_EXIT=%ERRORLEVEL%"
if not "%GALPET_EXIT%"=="0" pause
exit /b %GALPET_EXIT%

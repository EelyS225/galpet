@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -X utf8 -m galpet.recording
if errorlevel 1 pause

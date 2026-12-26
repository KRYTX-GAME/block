@echo off
cd /d "%~dp0"
set OPEN_GAME=1
where py >nul 2>nul
if errorlevel 1 goto python
py -3 server.py
goto finished
:python
python server.py
:finished
pause

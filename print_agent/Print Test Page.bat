@echo off
cd /d "%~dp0"
title PrintFlow - printer test
python print_agent.py printers
echo.
python print_agent.py test
pause

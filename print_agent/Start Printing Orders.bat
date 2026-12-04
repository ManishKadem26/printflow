@echo off
cd /d "%~dp0"
title PrintFlow - printing orders
python print_agent.py run
pause

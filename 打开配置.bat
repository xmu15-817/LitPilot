@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Opening .env ...
echo Put your key like this:  DEEPSEEK_API_KEY=sk-xxxx
echo Save, close Notepad, then restart LitPilot.
start "" notepad .env

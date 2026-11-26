@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 首选是在网页里填：启动后打开 http://127.0.0.1:8000/app ，点右上角齿轮。
rem 这个 .bat 保留为备用路径：服务起不来、人不在本机、或容器里写不进去的时候用它。

if not exist ".env" if exist ".env.example" copy /y ".env.example" ".env" >nul

echo Opening .env ...
echo.
echo Preferred: open http://127.0.0.1:8000/app , click "Model settings" at the top right.
echo            Fill the key there - it takes effect immediately, no restart needed.
echo.
echo Fallback (this file): put your key like this  DEEPSEEK_API_KEY=sk-xxxx
echo Then save, close Notepad, and RESTART LitPilot - .env is read only at startup.
start "" notepad .env

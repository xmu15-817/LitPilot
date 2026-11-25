@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
setlocal
cd /d "%~dp0"

rem 旧版本地演示链路：server.py + static/index.html，端口 8848。
rem 它保留 /api/choice（人机协同选方向）与 /api/ask（追问）两个端点，技术报告里讲的就是这条。
rem 新链路请用 start.bat。

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo .venv not found. Run start.bat once first.
    pause
    exit /b 1
)

echo Starting LitPilot legacy demo ...
echo Open http://127.0.0.1:8848 in your browser.
if not defined NO_BROWSER start "" http://127.0.0.1:8848
"%PY%" -m uvicorn server:app --host 127.0.0.1 --port 8848
pause
exit /b 0

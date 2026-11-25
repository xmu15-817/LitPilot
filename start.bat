@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
setlocal
cd /d "%~dp0"

rem LitPilot 主入口：新版链路（planner/executor/memory/synth + 六工具 + A/B/C/D 核对）。
rem 旧版本地演示仍在 start_legacy.bat（server.py + static/index.html，端口 8848）。

set "PY=.venv\Scripts\python.exe"

rem --- Step 0: .venv copied from another PC cannot work (its python.exe points
rem     to that PC's Python install). Detect it and rebuild instead of failing.
if exist "%PY%" (
    "%PY%" -c "import sys" >nul 2>nul
    if errorlevel 1 set "VENV_BROKEN=1"
)
if defined VENV_BROKEN (
    echo [0/3] Existing .venv is from another PC and cannot run here, rebuilding...
    rmdir /s /q .venv
)

rem --- Step 1: create the environment with whatever Python 3.10+ this PC has
if not exist "%PY%" (
    echo [1/3] Creating Python environment, may take 1-2 minutes...
    for %%V in (3.13 3.12 3.11 3.10) do (
        if not exist "%PY%" py -%%V -m venv .venv >nul 2>nul
    )
    if not exist "%PY%" python -m venv .venv >nul 2>nul
    if not exist "%PY%" python3 -m venv .venv >nul 2>nul
    if not exist "%PY%" goto nopython
)

set "PY=.venv\Scripts\python.exe"

rem --- Step 2: dependencies (only once). 按 requirements.txt 装：只装 fastapi/uvicorn
rem     会让 llm.py 在 import httpx 时炸掉，而这一步恰恰是别人第一次双击时最可能踩的。
rem     三级回退：官方源 -> 清华镜像 -> 不锁版本。前两个都可能被网络挡住，但总要能装上一个。
"%PY%" -c "import fastapi, uvicorn, pypdf, httpx, dotenv" >nul 2>nul
if errorlevel 1 (
    echo [2/3] Installing dependencies, only once... this can take 1-3 minutes.
    "%PY%" -m pip install -q --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo     Official index failed, trying Tsinghua mirror...
        "%PY%" -m pip install -q --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
    )
    if errorlevel 1 (
        echo     Pinned versions failed, installing unpinned...
        "%PY%" -m pip install -q --disable-pip-version-check fastapi uvicorn httpx pypdf python-dotenv
    )
    "%PY%" -c "import fastapi, uvicorn, pypdf, httpx, dotenv" >nul 2>nul
    if errorlevel 1 goto fail
)

if not exist ".env" if exist ".env.example" copy /y ".env.example" ".env" >nul

rem --- Port 8000 already in use? Then LitPilot is probably already running.
netstat -ano | findstr /r /c:":8000 .*LISTENING" >nul 2>nul
if not errorlevel 1 (
    echo.
    echo LitPilot seems to be running already - opening http://127.0.0.1:8000
    echo If that page does not load, close the other window and run start.bat again.
    if not defined NO_BROWSER start "" http://127.0.0.1:8000
    exit /b 0
)
echo [3/3] Starting LitPilot ...
echo Open http://127.0.0.1:8000 in your browser.
echo Keep this window open; closing it stops the program.
echo.
if not defined NO_BROWSER start "" http://127.0.0.1:8000
"%PY%" scripts\run_dev.py

echo.
echo Server stopped.
pause
exit /b 0

:nopython
echo.
echo FAILED to start: no usable Python found.
echo Install Python 3.10+ from https://www.python.org/downloads/windows/
echo During setup keep "Add python.exe to PATH" checked, then run start.bat again.
echo Run check.bat to see what is missing.
pause
exit /b 1

:fail
echo.
echo FAILED to start.
echo Need Python 3.10+ with 'Add python.exe to PATH' checked.
echo Run check.bat to see what is missing.
pause
exit /b 1

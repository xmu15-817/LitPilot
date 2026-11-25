@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
setlocal
cd /d "%~dp0"
echo ==== LitPilot environment check ====
echo.
echo [1] Python on this PC:
where py >nul 2>nul && py -0p
python --version 2>&1
echo.
echo [2] project venv + dependency bundle:
if exist ".venv\Scripts\python.exe" (echo     .venv present) else (echo     .venv MISSING - start.bat will create it)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" --version 2>&1
    ".venv\Scripts\python.exe" -c "import fastapi, uvicorn, pypdf, pdfplumber; print('    base dependencies OK', fastapi.__version__)" 2>&1
)
if exist ".packages\pydantic" (echo     .packages present) else (echo     .packages MISSING - run scripts\bootstrap_deps.py)
echo.
echo [3] new app imports (the same way start.bat does it):
".venv\Scripts\python.exe" -c "import sys; sys.path.insert(0,'.'); sys.path.append('.packages'); import app; print('    app import OK, routes:', len(app.app.routes))" 2>&1
echo.
echo [4] key files:
dir /b app.py executor.py planner.py memory.py synth.py schema.py tools\base.py web\index.html .env 2>&1
echo.
echo [5] ports 8000 (new) / 8848 (legacy) usage:
netstat -ano | findstr ":8000 :8848"
echo.
echo Done. Press any key to close.
pause >nul

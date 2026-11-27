@echo off
setlocal
chcp 65001 >nul
set "MD_DIR=%~dp0"
set "PY=%MD_DIR%.local-worker\venv\Scripts\python.exe"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "HELPER=%MD_DIR%.local-worker\dsh_brain_install_helper.py"
"%PY%" "%HELPER%" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo Exit code: %RC%
pause
exit /b %RC%

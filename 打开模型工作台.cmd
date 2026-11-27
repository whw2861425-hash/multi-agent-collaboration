@echo off
setlocal EnableExtensions

rem =====================================================================
rem  Model Desk - "open the workbench" entry point.  ASCII only on purpose.
rem
rem  Finds the native PowerShell 7 (pwsh.exe) that the workbench requires
rem  and runs the launcher .ps1 with it.  The script file name is built
rem  from Unicode code points, so this file does not depend on the console
rem  code page and survives cmd.exe re-encoding.
rem
rem  Arguments are forwarded, e.g.:
rem      this-file.cmd -NoBrowser -Port 8766
rem
rem =====================================================================

title Model Desk
set "MD_DIR=%~dp0"
set "MD_NAMECODE=0x6253,0x5F00,0x6A21,0x578B,0x5DE5,0x4F5C,0x53F0"
set "MD_PWSH="

call :resolve_pwsh

if defined MD_PWSH goto :run_native

echo Model Desk needs PowerShell 7 ^(pwsh.exe^).
echo Install it with:  winget install --id Microsoft.PowerShell
echo.
pause
exit /b 1

:run_native
"%MD_PWSH%" -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$n=(-join @(%MD_NAMECODE% | ForEach-Object {[char]$_}))+'.ps1'; & (Join-Path -Path $env:MD_DIR -ChildPath $n) %*"
set "MODEL_DESK_EXIT=%ERRORLEVEL%"

if "%MODEL_DESK_EXIT%"=="0" exit /b 0

echo.
echo Model Desk failed with exit code %MODEL_DESK_EXIT%.
echo This window will stay open so the error above can be read or copied.
pause
exit /b %MODEL_DESK_EXIT%

:resolve_pwsh
if defined MODEL_DESK_PWSH if exist "%MODEL_DESK_PWSH%" set "MD_PWSH=%MODEL_DESK_PWSH%"
if not defined MD_PWSH if defined ProgramW6432 if exist "%ProgramW6432%\PowerShell\7\pwsh.exe" set "MD_PWSH=%ProgramW6432%\PowerShell\7\pwsh.exe"
if not defined MD_PWSH if defined ProgramFiles if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" set "MD_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
if not defined MD_PWSH if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\Programs\PowerShell\7\pwsh.exe" set "MD_PWSH=%LOCALAPPDATA%\Programs\PowerShell\7\pwsh.exe"
if not defined MD_PWSH for %%P in (pwsh.exe) do set "MD_PWSH=%%~$PATH:P"
if not defined MD_PWSH if defined USERPROFILE if exist "%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe" set "MD_PWSH=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe"
goto :eof

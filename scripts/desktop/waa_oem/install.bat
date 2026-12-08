@echo off
setlocal enabledelayedexpansion

if not exist "C:\dynbench" mkdir "C:\dynbench"
set "LOGFILE=C:\dynbench\install.log"
echo [%DATE% %TIME%] DynBench win-base install.bat starting... > "%LOGFILE%"

REM Wait briefly for guest networking and Samba share to initialize.
timeout /t 15 /nobreak >nul 2>&1

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\OEM\setup_win_base.ps1" >> "%LOGFILE%" 2>&1
set "RC=%ERRORLEVEL%"
echo [%DATE% %TIME%] setup_win_base.ps1 exited with code %RC% >> "%LOGFILE%"

if exist "\\host.lan\Data" (
    copy /Y "%LOGFILE%" "\\host.lan\Data\install.log" >nul 2>&1
)

exit /b %RC%

@echo off
setlocal
rem Default: launch the graphical workbench (mouse-clickable).
rem Use "--console" to fall back to the text-menu version (run-flow.ps1).
if /i "%~1"=="--console" (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0run-flow.ps1" %2 %3 %4 %5 %6 %7 %8 %9
) else (
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0run-flow-gui.ps1" %*
)
set "CODE=%ERRORLEVEL%"
rem Keep the window open when startup failed, so the PowerShell error stays readable.
if not "%CODE%"=="0" (
    echo.
    echo [ERROR] Startup failed with exit code %CODE%.
    echo Read the PowerShell error message above, then press any key (or wait).
    timeout /t 60 >nul
)
exit /b %CODE%

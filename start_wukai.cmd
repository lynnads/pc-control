@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

rem ============================================================
rem  梦幻西游五开一键启动：启动 5 个客户端 + 3x2 摆位 + 推进到登录页
rem  换电脑可直接双击本文件；首次运行会自动安装依赖。
rem
rem  可选环境变量（不设则用默认值）：
rem    PC_CONTROL_GAME_DIR  游戏安装目录，默认 D:\soft\梦幻
rem    PC_CONTROL_MONITOR   目标显示器序号，默认 2（外接屏）
rem ============================================================

rem ---- my.exe 需要管理员权限：非管理员时自提权重启 ----
powershell -NoProfile -Command "if(([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){exit 0}else{exit 1}"
if errorlevel 1 (
    echo Requesting administrator privileges...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

rem ---- 自动定位 Python 3：优先项目 .venv -> py 启动器 -> PATH 中的 python -> 常见安装目录 ----
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
if not defined PY for /f "delims=" %%p in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
if not defined PY for %%p in (
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
    "C:\Python310\python.exe"
) do if not defined PY if exist %%~p set "PY=%%~p"

if not defined PY (
    echo.
    echo [ERROR] 未找到 Python 3，请先安装 Python 3.10+ 并勾选 "Add Python to PATH"。
    echo         下载: https://www.python.org/downloads/windows/
    echo.
    pause
    exit /b 1
)
echo === Python: "%PY%"

rem ---- 首次运行自动安装依赖（探测五开流程实际需要的包）----
"%PY%" -c "import mss, PIL, numpy, cv2, openai, uiautomation, rapidocr_onnxruntime" 2>nul
if errorlevel 1 (
    echo === 检测到依赖缺失，正在安装 requirements.txt ...
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] 依赖安装失败，请检查网络后重试，或手动执行: pip install -r requirements.txt
        pause
        exit /b 1
    )
)

echo === 启动预留格自动吸附监视器（独立窗口）===
start "snap-slot" /min "%PY%" scripts\snap_slot.py

echo === 五开：启动 5 个客户端 + 3+2 摆位 + 推进到登录页 ===
"%PY%" scripts\layout_real.py --count 5

echo.
echo === 完成。游戏窗口保留，按任意键关闭本控制台 ===
pause

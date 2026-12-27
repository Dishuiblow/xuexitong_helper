@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo 未找到项目虚拟环境，请先在项目目录创建 .venv 并安装学习通助手。
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -m xuexitong_helper %*
set "result=%errorlevel%"
echo.
pause
exit /b %result%

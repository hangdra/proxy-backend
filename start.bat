@echo off
rem ============================================================
rem  Proxy Console - Windows 启动脚本
rem  免安装：优先使用同目录 runtime\python.exe（打包自带），
rem          没有时回退到系统里的 py / python。
rem  停止服务：在本窗口按 Ctrl+C（会先回收 hysteria / sing-box 子进程）。
rem ============================================================
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

rem 数据目录：config.json 与客户端日志都在这里
set "DATA_DIR=%~dp0data"
rem 内置的 Windows 客户端
set "HYSTERIA_BIN=%~dp0bin\hysteria.exe"
set "SINGBOX_BIN=%~dp0bin\sing-box.exe"
rem 本机运行不需要容器里的回环地址映射
set "HOST_ALIAS="
rem 统一 UTF-8 输出，避免中文日志乱码或编码报错
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONHOME="
set "PYTHONPATH="

if exist "%~dp0runtime\python.exe" (
    "%~dp0runtime\python.exe" "%~dp0main.py"
    goto :finished
)

where py >nul 2>nul
if not errorlevel 1 (
    py -3 "%~dp0main.py"
    goto :finished
)

where python >nul 2>nul
if not errorlevel 1 (
    python "%~dp0main.py"
    goto :finished
)

echo.
echo [错误] 没有找到可用的 Python 运行时。
echo 本压缩包应自带 runtime\python.exe；如果它被安全软件删除，
echo 请重新解压本包，或安装 Python 3.9+ 后再运行本脚本。
echo 下载地址：https://www.python.org/downloads/windows/
echo.
pause
exit /b 1

:finished
echo.
echo [提示] 主进程已退出。如果还有 hysteria / sing-box 残留进程，可运行 stop.bat 清理。
pause

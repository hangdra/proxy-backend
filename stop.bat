@echo off
rem ============================================================
rem  清理本程序启动的 hysteria / sing-box 客户端子进程。
rem  正常停服务请先在主窗口按 Ctrl+C，让程序自己回收子进程；
rem  只有当主窗口被强行关闭、子进程残留时才需要运行本脚本。
rem ============================================================
setlocal
chcp 65001 >nul

echo 正在结束 hysteria / sing-box 客户端...
taskkill /F /IM hysteria.exe >nul 2>nul
if not errorlevel 1 echo   hysteria.exe 已结束
taskkill /F /IM sing-box.exe >nul 2>nul
if not errorlevel 1 echo   sing-box.exe 已结束

echo.
echo 完成。如果控制台主窗口还开着，请回到该窗口按 Ctrl+C 正常退出。
pause

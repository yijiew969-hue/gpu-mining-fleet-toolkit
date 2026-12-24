@echo off
rem ============================================================
rem  局域网矿机监控 (Rust 版) 启动器
rem  双击即跑: 没有 release 构建就先构建, 然后启动 GUI
rem  运行状态文件 (logs\ pull.log crash.log cols.json 等) 全部
rem  落在 exe 旁边, 与 Python 版目录完全隔离
rem ============================================================
setlocal
cd /d "%~dp0"

if not exist "target\release\lanmon.exe" (
    echo 未找到 release 构建, 开始构建...
    call build.bat
    if errorlevel 1 exit /b 1
)

start "" "target\release\lanmon.exe" %*
endlocal
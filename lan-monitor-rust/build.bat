@echo off
rem ============================================================
rem  lan-monitor Rust 版构建脚本
rem  工具链: rustup stable-x86_64-pc-windows-gnu + winlibs mingw64
rem  (winget id: BrechtSanders.WinLibs.POSIX.MSVCRT)
rem ============================================================
setlocal
cd /d "%~dp0"

set "MINGW=%LOCALAPPDATA%\Microsoft\WinGet\Packages\BrechtSanders.WinLibs.POSIX.MSVCRT_Microsoft.Winget.Source_8wekyb3d8bbwe\mingw64\bin"
if not exist "%MINGW%\gcc.exe" (
    echo [错误] 未找到 winlibs mingw64: %MINGW%
    echo 安装: winget install -e --id BrechtSanders.WinLibs.POSIX.MSVCRT
    pause
    exit /b 1
)
set "PATH=%USERPROFILE%\.cargo\bin;%MINGW%;%PATH%"
rem TMP 必须是 Windows 格式路径 (某些终端包装器会塞进 MSYS 风格 /c/... 路径,
rem 原生 dlltool 解析不了会报 "Cannot create temporary file in C:\c\...")
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"

cargo build --release %*
if errorlevel 1 (
    echo.
    echo [构建失败] 请把上面的错误信息发给 AI 助手排查
    pause
    exit /b 1
)
echo.
echo [构建成功] target\release\lanmon.exe
endlocal
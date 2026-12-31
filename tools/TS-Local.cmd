@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || goto unavailable
if not exist ".\current.sha256" goto unavailable
if not exist ".\start_local.py" goto unavailable
if not exist "%SystemRoot%\System32\wsl.exe" goto unavailable
"%SystemRoot%\System32\reg.exe" query "HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss" /v DefaultDistribution >nul 2>&1
if errorlevel 1 goto unavailable
"%SystemRoot%\System32\wsl.exe" --exec /usr/bin/python3 -I -B ./start_local.py
if not errorlevel 1 exit /b 0
:unavailable
echo 请在完整解压后的本机包中运行。需要已配置的 WSL 和 Linux 中的 Python 3.11 或以上。
echo 请查看同目录操作清单。此入口不安装软件、不修改系统设置。
pause
exit /b 1

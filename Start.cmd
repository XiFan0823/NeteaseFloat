@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "NODE_OPTIONS="
set "NODE_PATH="
set "NCM_CONTROL_PORT="
set "PYTHONHOME="
set "PYTHONPATH="
set "NETEASEFLIGHT_HOME="
set "PATH=%CD%\.runtime\tools;%CD%\.runtime\tools\Lib\site-packages\PySide6;%PATH%"
if /i "%~1"=="--check" goto check
if /i "%~1"=="--setup" goto setup
if not "%~1"=="" goto usage
if not exist ".runtime\ready" goto setup
if not exist ".runtime\tools\pythonw.exe" goto setup
if not exist ".runtime\tools\node.exe" goto setup
if not exist "nf\native\windows_capture.pyd" goto setup
if not exist "ncm_pkg\node_modules\loopback-capture\prebuilds\win32-x64\loopback_capture_addon.node" goto setup
goto run
:setup
call setup\install.cmd
if errorlevel 1 goto fail
if /i "%~1"=="--setup" goto ok
:run
start "" "%CD%\.runtime\tools\pythonw.exe" -I -B -X utf8 "%CD%\main.py"
if errorlevel 1 goto fail
goto ok
:check
if not exist ".runtime\tools\python.exe" goto missing
".runtime\tools\python.exe" -I -B -X utf8 setup\bootstrap.py --check
if errorlevel 1 goto fail
:ok
popd
exit /b 0
:missing
echo 未找到本地运行环境。请先运行 Start.cmd --setup
goto fail
:usage
echo Usage: Start.cmd [--setup ^| --check]
popd
exit /b 2
:fail
echo 启动失败。请检查上方提示和 QUICKSTART.txt。
if "%~1"=="" if not defined NF_UNATTENDED pause
popd
exit /b 1

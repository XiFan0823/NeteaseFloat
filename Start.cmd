@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "PATH=%SystemRoot%\System32;%SystemRoot%;%SystemRoot%\System32\Wbem;%SystemRoot%\System32\WindowsPowerShell\v1.0"
set "PATHEXT=.COM;.EXE;.BAT;.CMD"
set "NoDefaultCurrentDirectoryInExePath=1"
set "NF_OLD_CP="
for /f "tokens=2 delims=:" %%P in ('chcp') do set "NF_OLD_CP=%%P"
chcp 65001 >nul
rem Keep UTF-8 messages before all GOTO statements. CMD seeks to labels by byte offset.
set "NF_NO_DIR=无法进入程序所在目录。请完整解压到个人文件夹后重试。"
set "NF_INCOMPLETE=程序文件不完整。请把 ZIP 中所有内容一起解压到新文件夹。"
set "NF_MISSING=未找到本地运行环境。请先运行 Start.cmd --setup"
set "NF_FAILED=启动失败。请检查上方提示和 QUICKSTART.txt。"
pushd "%~dp0" || goto unavailable
rem Keep the user's shell intact. Ignore variables injected by other Qt/Python/Node apps.
for %%V in (NODE_OPTIONS NODE_PATH NODE_ICU_DATA NCM_CONTROL_PORT NCM_EXE PYTHONHOME PYTHONPATH PYTHONSTARTUP __PYVENV_LAUNCHER__ NETEASEFLIGHT_HOME QT_QPA_PLATFORM QT_QPA_PLATFORM_PLUGIN_PATH QT_QPA_PLATFORMTHEME QT_PLUGIN_PATH QT_QPA_GENERIC_PLUGINS QML_IMPORT_PATH QML2_IMPORT_PATH) do set "%%V="
set "PATH=%CD%\.runtime\tools;%CD%\.runtime\tools\Lib\site-packages\PySide6;%PATH%"
if /i "%~1"=="--check" goto check
if /i "%~1"=="--setup" goto setup
if not "%~1"=="" goto usage
if not exist ".runtime\ready" goto setup
if not exist ".runtime\tools\python.exe" goto setup
if not exist ".runtime\tools\pythonw.exe" goto setup
if not exist ".runtime\tools\python313.dll" goto setup
if not exist ".runtime\tools\Lib\site-packages\PySide6\Qt6Core.dll" goto setup
if not exist ".runtime\tools\Lib\site-packages\PySide6\plugins\platforms\qwindows.dll" goto setup
if not exist ".runtime\tools\node.exe" goto setup
if not exist "nf\native\windows_capture.pyd" goto setup
if not exist "ncm_pkg\node_modules\loopback-capture\prebuilds\win32-x64\loopback_capture_addon.node" goto setup
if not exist "ncm_pkg\node_modules\loopback-capture\dist\index.cjs" goto setup
if not exist "ncm_pkg\node_modules\bindings\bindings.js" goto setup
if not exist "ncm_pkg\node_modules\file-uri-to-path\index.js" goto setup
goto run
:setup
if not exist "setup\install.cmd" goto incomplete
if not exist "setup\bootstrap.py" goto incomplete
if not exist "setup\python-lock.json" goto incomplete
if not exist "main.py" goto incomplete
call setup\install.cmd
if errorlevel 1 goto fail
if /i "%~1"=="--setup" goto ok
:run
if not exist "main.py" goto incomplete
start "" "%CD%\.runtime\tools\pythonw.exe" -I -B -X utf8 "%CD%\main.py"
if errorlevel 1 goto fail
goto ok
:check
if not exist ".runtime\tools\python.exe" goto missing
if not exist "setup\bootstrap.py" goto incomplete
".runtime\tools\python.exe" -I -B -X utf8 setup\bootstrap.py --check
if errorlevel 1 goto fail
:ok
set "NF_RESULT=0"
goto finish
:missing
echo %NF_MISSING%
goto fail
:usage
echo Usage: Start.cmd [--setup ^| --check]
set "NF_RESULT=2"
goto finish
:incomplete
echo %NF_INCOMPLETE%
:fail
echo %NF_FAILED%
set "NF_RESULT=1"
if "%~1"=="" if not defined NF_UNATTENDED pause
:finish
popd
if defined NF_OLD_CP chcp %NF_OLD_CP% >nul
exit /b %NF_RESULT%
:unavailable
echo %NF_NO_DIR%
if "%~1"=="" if not defined NF_UNATTENDED pause
if defined NF_OLD_CP chcp %NF_OLD_CP% >nul
exit /b 1

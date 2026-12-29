@echo off
setlocal
set "sync_python=py -3"
where py >nul 2>nul
if errorlevel 1 set "sync_python=python"
%sync_python% -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if errorlevel 1 (
    echo Install Python 3.10+ and check py -3 --version or python --version. 1>&2
    if "%~1"=="" pause
    exit /b 2
)
%sync_python% -X utf8 "%~dp0scripts\1c-sync.py" %*
set "sync_exit=%errorlevel%"
if not "%sync_exit%"=="0" if "%~1"=="" pause
exit /b %sync_exit%

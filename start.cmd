@echo off
setlocal
pushd "%~dp0" || goto failed
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 (
    py -3 launcher.py %*
) else (
    python -c "import sys" >nul 2>&1
    if errorlevel 1 goto missing_python
    python launcher.py %*
)
if errorlevel 1 goto failed
popd
exit /b 0

:missing_python
echo Python 3 was not found. Install Python and enable Add Python to PATH.
:failed
echo AI Collab could not start.
pause
exit /b 1

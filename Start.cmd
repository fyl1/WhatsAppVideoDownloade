@echo off
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>&1
    if errorlevel 1 (
        python -m venv .venv || goto failed
    ) else (
        py -3 -m venv .venv || goto failed
    )
)
".venv\Scripts\python.exe" -c "import comtypes; import PySide6.QtWidgets; import pywinauto" >nul 2>&1
if errorlevel 1 (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
    ".venv\Scripts\python.exe" -c "import comtypes; import PySide6.QtWidgets; import pywinauto" || goto failed
)
start "" ".venv\Scripts\pythonw.exe" "%CD%\main.py" || goto failed
popd
exit /b 0

:failed
echo.
echo Setup failed. Verify that Python is installed and Python packages are available.
pause
popd
exit /b 1

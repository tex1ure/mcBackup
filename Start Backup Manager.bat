@echo off
setlocal EnableExtensions

set "APP_DIR=%~dp0"
set "APP_SCRIPT=%APP_DIR%app.py"

if not exist "%APP_SCRIPT%" (
    echo [mcBackup] Error: app.py not found in "%APP_DIR%".
    pause
    exit /b 1
)

set "PYTHONW="

:: 1. Prefer pythonw.exe next to a working python.exe on PATH (skip Windows Store stub)
for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined PYTHONW (
        echo "%%P" | findstr /I /C:"WindowsApps" >nul
        if errorlevel 1 (
            "%%P" -c "import tkinter" >nul 2>&1
            if not errorlevel 1 (
                if exist "%%~dpPpythonw.exe" (
                    set "PYTHONW=%%~dpPpythonw.exe"
                ) else (
                    set "PYTHONW=%%P"
                )
            )
        )
    )
)

:: 2. Fallback to standard per-user and system Python installations
if not defined PYTHONW (
    for %%B in ("%LOCALAPPDATA%\Programs\Python" "%LOCALAPPDATA%\Python" "%ProgramFiles%" "%ProgramFiles(x86)%") do (
        if exist "%%~B" (
            for /d %%D in ("%%~B\Python*") do (
                if not defined PYTHONW if exist "%%~D\python.exe" (
                    "%%~D\python.exe" -c "import tkinter" >nul 2>&1
                    if not errorlevel 1 (
                        if exist "%%~D\pythonw.exe" (
                            set "PYTHONW=%%~D\pythonw.exe"
                        ) else (
                            set "PYTHONW=%%~D\python.exe"
                        )
                    )
                )
            )
        )
    )
)

if not defined PYTHONW (
    echo [mcBackup] Python 3 with Tkinter was not found.
    echo Please install Python 3 from https://www.python.org/downloads/ and try again.
    pause
    exit /b 1
)

start "" /D "%APP_DIR%" "%PYTHONW%" "%APP_SCRIPT%"
exit /b 0

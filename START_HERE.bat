@echo off
setlocal
cd /d "%~dp0"
title Biblion

:menu
cls
echo ==============================================================
echo   BIBLION - START HERE
echo ==============================================================
echo.
echo  1. Configure local settings (.env)
echo  2. Run the tests
echo  3. Start the website at http://127.0.0.1:5080
echo  4. Open the Render deployment guide
echo  5. Exit
echo.
choice /C 12345 /N /M "Choose a number: "
if errorlevel 5 goto end
if errorlevel 4 goto deploy
if errorlevel 3 goto run
if errorlevel 2 goto test
if errorlevel 1 goto configure

:configure
call :ensure_env
echo.
echo Optional: GEMINI_API_KEY for Biblion AI, HOD_ACTIVATION_CODE to register a
echo Head of Department. Save and close Notepad to return to the menu.
notepad .env
goto menu

:test
call :ensure_python requirements-dev.txt || goto menu
.venv\Scripts\python.exe -m pytest
pause
goto menu

:run
call :ensure_env
call :ensure_python requirements.txt || goto menu
echo.
echo Biblion is starting at http://127.0.0.1:5080 - press Ctrl+C to stop.
.venv\Scripts\python.exe app.py
pause
goto menu

:deploy
notepad DEPLOY_RENDER.md
goto menu

:ensure_env
if not exist ".env" (
  copy /Y ".env.example" ".env" >nul
  echo Created .env from .env.example.
)
exit /b 0

:ensure_python
where py >nul 2>nul
if errorlevel 1 (
  echo Python 3.13 is required: https://www.python.org/downloads/
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv || goto setup_failed
)
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r %1 || goto setup_failed
exit /b 0

:setup_failed
echo Setup failed. Check your internet connection and Python installation.
pause
exit /b 1

:end
endlocal

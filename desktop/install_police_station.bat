@echo off
setlocal
title Sajag Police CAD - Workstation Installer

set "INSTALL_DIR=%LOCALAPPDATA%\SajagPoliceCAD"
set "EXE_NAME=Sajag_Police_CAD.exe"

echo ==================================================
echo   SAJAG POLICE CAD COMMAND - WORKSTATION INSTALLER
echo ==================================================
echo.

if not exist "%~dp0%EXE_NAME%" (
    echo [ERROR] %EXE_NAME% not found next to this installer!
    pause
    exit /b 1
)

if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"

copy /Y "%~dp0%EXE_NAME%" "%INSTALL_DIR%\%EXE_NAME%" >nul
if exist "%~dp0config.json" (
    if not exist "%INSTALL_DIR%\config.json" (
        copy /Y "%~dp0config.json" "%INSTALL_DIR%\config.json" >nul
    )
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$s1 = $ws.CreateShortcut([Environment]::GetFolderPath('Desktop') + '\Sajag Police CAD.lnk'); " ^
  "$s1.TargetPath = '%INSTALL_DIR%\%EXE_NAME%'; " ^
  "$s1.WorkingDirectory = '%INSTALL_DIR%'; " ^
  "$s1.Description = 'Sajag Police Station Emergency CAD Dashboard'; " ^
  "$s1.Save(); " ^
  "$sm = [Environment]::GetFolderPath('Programs') + '\Sajag Police CAD.lnk'; " ^
  "$s2 = $ws.CreateShortcut($sm); " ^
  "$s2.TargetPath = '%INSTALL_DIR%\%EXE_NAME%'; " ^
  "$s2.WorkingDirectory = '%INSTALL_DIR%'; " ^
  "$s2.Description = 'Sajag Police Station Emergency CAD Dashboard'; " ^
  "$s2.Save();"

echo.
echo [SUCCESS] Installed to: %INSTALL_DIR%
echo [SUCCESS] Desktop and Start Menu shortcuts created: "Sajag Police CAD"
echo.
set /p LAUNCH="Launch Sajag Police CAD now? (Y/N): "
if /I "%LAUNCH%"=="Y" start "" "%INSTALL_DIR%\%EXE_NAME%"
endlocal

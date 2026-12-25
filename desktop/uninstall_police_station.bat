@echo off
setlocal
title Sajag Police CAD - Uninstaller

set "INSTALL_DIR=%LOCALAPPDATA%\SajagPoliceCAD"
taskkill /F /IM Sajag_Police_CAD.exe >nul 2>&1

del /Q "%USERPROFILE%\Desktop\Sajag Police CAD.lnk" >nul 2>&1
del /Q "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Sajag Police CAD.lnk" >nul 2>&1
if exist "%INSTALL_DIR%" rmdir /S /Q "%INSTALL_DIR%"

echo [SUCCESS] Sajag Police CAD uninstalled cleanly.
pause
endlocal

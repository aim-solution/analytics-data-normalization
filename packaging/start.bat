@echo off
rem Launcher for Windows: opens ADN in this folder. Text shown to the user comes from adn.exe itself.
chcp 65001 >nul
cd /d "%~dp0"
rem Remove the "downloaded from the Internet" mark so SmartScreen does not block adn.exe
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -File | Unblock-File" >nul 2>&1
set "PATH=%~dp0;%PATH%"
adn.exe run
cmd /k

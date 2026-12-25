@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Waypoint ZH Rebuild
:start
python zh_tool.py menu
set /p choice=Select 1/2/3/0:
if "%choice%"=="1" goto scan
if "%choice%"=="2" goto build
if "%choice%"=="3" goto showhelp
if "%choice%"=="0" exit /b
echo Invalid option.
goto start
:scan
python zh_tool.py scan
goto pause1
:build
python zh_tool.py build
goto pause1
:showhelp
python zh_tool.py help
goto pause1
:pause1
echo.
pause
goto start

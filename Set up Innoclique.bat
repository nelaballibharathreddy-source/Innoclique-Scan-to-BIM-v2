@echo off
rem Double-click to set Innoclique up on this computer, or to repair the setup: Python 3.11, the server packages (the
rem tested versions) and the free ODA File Converter for DWG drawings. "Start Innoclique.bat" and F5 in VS Code also do
rem this by themselves the first time, so you only need this file to repair a broken setup.
title Innoclique setup
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup_innoclique.ps1" -Repair
pause

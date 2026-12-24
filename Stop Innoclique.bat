@echo off
rem Double-click to stop the Innoclique server (it runs in the background after "Start Innoclique.bat").
title Stopping Innoclique
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop_innoclique.ps1"

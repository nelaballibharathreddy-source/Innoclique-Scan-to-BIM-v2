@echo off
rem Double-click to start Innoclique from this folder (the site, the 3D model generator and the scan check).
rem It stops an older Innoclique server on port 8000, starts this copy in the background (no window to keep open)
rem and opens http://localhost:8000 when it is ready. "Stop Innoclique.bat" stops it.
rem The first time it also sets everything up (Python 3.11, the packages, the DWG converter): that takes a few minutes.
title Starting Innoclique
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_innoclique.ps1"
if errorlevel 1 pause

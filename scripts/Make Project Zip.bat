@echo off
rem Double-click to pack the whole project into one ZIP in this folder.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_zip.ps1"

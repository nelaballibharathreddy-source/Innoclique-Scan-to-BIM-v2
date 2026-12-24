@echo off
rem Double-click to run every test of the project; the results go to test_log.txt in this folder.
title Innoclique tests (running...)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_tests.ps1"

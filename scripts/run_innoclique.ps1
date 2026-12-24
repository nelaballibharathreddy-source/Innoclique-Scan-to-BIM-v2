# Runs Innoclique in this terminal -> http://localhost:8000 (the CAD vs Revit checker, the 3D model generator, the
# scan check, BIM export and room from photos). This is what F5 and Ctrl+Shift+B run in VS Code.
#
#   1. The first time (or after the package list changed) it sets everything up: setup_innoclique.ps1.
#   2. It stops an Innoclique server that is already running on port 8000 (another copy, "Start Innoclique.bat").
#   3. It starts the server here, with its messages in this terminal, and opens the site in the browser when it is ready.
# Stop it with Ctrl+C in this terminal (or the red square in VS Code).
#
# From PowerShell in the project folder:  powershell -ExecutionPolicy Bypass -File .\scripts\run_innoclique.ps1
#   -NoBrowser   do not open the browser
param([switch]$NoBrowser)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot   # the project folder (this script is in its scripts folder)
$backend = Join-Path $root 'backend'
$python = Join-Path $backend '.venv\Scripts\python.exe'
$url = 'http://localhost:8000'

& (Join-Path $PSScriptRoot 'setup_innoclique.ps1') -IfNeeded
if ($LASTEXITCODE -ne 0) { exit 1 }

& (Join-Path $PSScriptRoot 'stop_innoclique.ps1') -Quiet
if ($LASTEXITCODE -ne 0) { exit 1 }

if (-not $NoBrowser) {
    # Opens the site once the server answers (in the background, so the server's messages show here meanwhile).
    Start-Job -ArgumentList $url -ScriptBlock {
        param($u)
        $ProgressPreference = 'SilentlyContinue'
        $deadline = (Get-Date).AddMinutes(3)
        while ((Get-Date) -lt $deadline) {
            try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://127.0.0.1:8000/api/projects').StatusCode -eq 200) { Start-Process $u; return } } catch {}
            Start-Sleep -Seconds 1
        }
    } | Out-Null
}

Write-Host ''
Write-Host "Starting Innoclique at $url  (keep this terminal open; Ctrl+C stops it)" -ForegroundColor Green
Write-Host 'Wait for "Uvicorn running on http://127.0.0.1:8000"; the browser opens by itself.'
Write-Host ''
$env:PYTHONUNBUFFERED = '1'
Push-Location $backend
try {
    & $python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
} finally {
    Pop-Location
    Get-Job | Remove-Job -Force -ErrorAction SilentlyContinue
}

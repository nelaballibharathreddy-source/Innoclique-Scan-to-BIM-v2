# Starts the merged Innoclique site on ONE server -> http://localhost:8000
#   the CAD vs Revit page with the 3D model generator (and the scan check) in its "3D model" section.
# The server runs in the BACKGROUND, with no window to close by mistake; its messages go to
#   backend\server_log.txt. Stop it with "Stop Innoclique.bat" (or by restarting the computer).
# Run from PowerShell:  .\scripts\start_innoclique.ps1     (or double-click "Start Innoclique.bat" in the project folder)
#   .\scripts\start_innoclique.ps1 -Window   runs the server in its own window instead (keep that window open).
param([switch]$Window)

$root = Split-Path -Parent $PSScriptRoot   # the project folder (this script is in its scripts folder)
# Windows PowerShell draws a progress bar while Invoke-WebRequest reads a page, which made reading the 0.5 MB site
# page take about a minute at every start. Without the bar it takes a moment.
$ProgressPreference = 'SilentlyContinue'
$backend = Join-Path $root 'backend'
$python = Join-Path $backend '.venv\Scripts\python.exe'

# The first time (or after the package list changed): set everything up (Python 3.11, the packages, the DWG converter).
# When the setup is complete this takes a second.
& (Join-Path $PSScriptRoot 'setup_innoclique.ps1') -IfNeeded
if ($LASTEXITCODE -ne 0) { exit 1 }

# An Innoclique server that is already running (for example from another copy of the project) holds port 8000 and
# would go on showing that copy's page. Stop it first. Any other program on port 8000 is left alone.
$page = ''
try { $page = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://127.0.0.1:8000/').Content } catch {}
if ($page) {
    if ($page -notmatch 'Innoclique') {
        Write-Host 'Port 8000 is used by another program. Close it and run this again.' -ForegroundColor Red
        exit 1
    }
    Write-Host 'Stopping the Innoclique server that is already running on port 8000...'
    for ($k = 0; $k -lt 6; $k++) {
        $listen = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
        if ($listen.Count -eq 0) { break }
        foreach ($c in $listen) {
            Get-CimInstance Win32_Process -Filter "ParentProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
            Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Seconds 1
    }
    if (@(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue).Count -gt 0) {
        Write-Host 'The old server could not be stopped. Restart the computer and run this again.' -ForegroundColor Red
        exit 1
    }
}

$log = Join-Path $backend 'server_log.txt'
$errLog = Join-Path $backend 'server_errors.txt'
if ($Window) {
    # The paths go inside single quotes in the server window's command, so any ' in them (as in
    # C:\Users\Engineer's\...) is doubled; without this the window failed to start for user names with an apostrophe.
    $backendQ = $backend.Replace("'", "''")
    $pythonQ = $python.Replace("'", "''")
    Start-Process powershell -ArgumentList '-NoExit', '-Command',
        "`$Host.UI.RawUI.WindowTitle = 'Innoclique server (http://localhost:8000) - keep open'; Set-Location '$backendQ'; & '$pythonQ' -m uvicorn app.main:app --host 127.0.0.1 --port 8000"
} else {
    # No window: the server's messages go to server_log.txt (requests) and server_errors.txt (start-up, warnings,
    # errors; uvicorn writes its log there).
    $env:PYTHONUNBUFFERED = '1'
    Start-Process -FilePath $python -WorkingDirectory $backend -WindowStyle Hidden `
        -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000' `
        -RedirectStandardOutput $log -RedirectStandardError $errLog
}

# Open the site once the server answers.
Write-Host 'Starting the Innoclique server...'
$deadline = (Get-Date).AddSeconds(120)
$up = $false
while ((Get-Date) -lt $deadline) {
    try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://127.0.0.1:8000/').StatusCode -eq 200) { $up = $true; break } } catch {}
    Start-Sleep -Seconds 1
}
if (-not $up) {
    Write-Host 'The server did not answer within 2 minutes.' -ForegroundColor Red
    if (-not $Window -and (Test-Path $errLog)) {
        Write-Host 'Its last messages (backend\server_errors.txt):'
        Get-Content -LiteralPath $errLog -Tail 25
    }
    exit 1
}
Start-Process 'http://localhost:8000'
Write-Host ''
Write-Host 'Innoclique is running at http://localhost:8000 (press Ctrl+F5 there if an old page still shows).' -ForegroundColor Green
if (-not $Window) {
    Write-Host 'It runs in the background: this window can be closed. To stop it, double-click "Stop Innoclique.bat".'
    Start-Sleep -Seconds 6
}

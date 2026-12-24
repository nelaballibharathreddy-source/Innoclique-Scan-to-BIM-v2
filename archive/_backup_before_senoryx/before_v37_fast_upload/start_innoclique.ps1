# Starts the merged Innoclique site on ONE server, in its own window (keep it open):
#   the CAD vs Revit page with the 3D model generator in its "3D model" section -> http://localhost:8000
# Run from PowerShell:  .\start_innoclique.ps1     (or double-click "Start Innoclique.bat" in this folder)

$root = $PSScriptRoot
$python = Join-Path $root 'generator\backend\.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Host 'The server is not set up yet. See "First-time setup" in README.md.' -ForegroundColor Yellow
    exit 1
}

# Build the 3D model generator's page into the site when it is missing.
if (-not (Test-Path (Join-Path $root 'cad-revit\3d\index.html'))) {
    Write-Host 'Building the 3D model generator page...'
    Push-Location (Join-Path $root 'generator\frontend')
    npm run build
    Pop-Location
}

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
        Write-Host 'The old server could not be stopped. Close its window (or restart the computer) and run this again.' -ForegroundColor Red
        exit 1
    }
}

# The paths go inside single quotes in the server window's command, so any ' in them (as in C:\Users\Engineer's\...)
# is doubled; without this the server window failed to start for user names with an apostrophe.
$backendQ = (Join-Path $root 'generator\backend').Replace("'", "''")
$pythonQ = $python.Replace("'", "''")
Start-Process powershell -ArgumentList '-NoExit', '-Command',
    "`$Host.UI.RawUI.WindowTitle = 'Innoclique server (http://localhost:8000) - keep open'; Set-Location '$backendQ'; & '$pythonQ' -m uvicorn app.main:app --host 127.0.0.1 --port 8000"

# Open the site once the server answers.
$deadline = (Get-Date).AddSeconds(90)
$up = $false
while ((Get-Date) -lt $deadline) {
    try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://localhost:8000/').StatusCode -eq 200) { $up = $true; break } } catch {}
    Start-Sleep -Seconds 1
}
if (-not $up) {
    Write-Host 'The server did not answer within 90 seconds. Look at the server window for the error.' -ForegroundColor Red
    exit 1
}
Start-Process 'http://localhost:8000'
Write-Host 'Innoclique is running at http://localhost:8000 (press Ctrl+F5 there if an old page still shows)'

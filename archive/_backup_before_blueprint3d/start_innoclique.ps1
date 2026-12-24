# Starts the merged Innoclique site on ONE server, in its own window (keep it open):
#   the CAD vs Revit page with the 3D model generator in its "3D model" section -> http://localhost:8000
# Run from PowerShell:  .\start_innoclique.ps1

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

Start-Process powershell -ArgumentList '-NoExit', '-Command',
    "`$Host.UI.RawUI.WindowTitle = 'Innoclique server (http://localhost:8000) - keep open'; Set-Location '$root\generator\backend'; & '$python' -m uvicorn app.main:app --host 127.0.0.1 --port 8000"

# Open the site once the server answers.
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://localhost:8000/').StatusCode -eq 200) { break } } catch {}
    Start-Sleep -Seconds 1
}
Start-Process 'http://localhost:8000'
Write-Host 'Innoclique is running at http://localhost:8000'

# Stops the Innoclique server on port 8000 (started by "Start Innoclique.bat"). Any other program on port 8000 is
# left alone. Double-click "Stop Innoclique.bat", or run .\scripts\stop_innoclique.ps1 from PowerShell.
#   -Quiet   used by run_innoclique.ps1 and start_innoclique.ps1 before they start the server: no pauses, and no message
#            when nothing is running.
param([switch]$Quiet)
$ProgressPreference = 'SilentlyContinue'
function Pause-ForReading($seconds) { if (-not $Quiet) { Start-Sleep -Seconds $seconds } }
$page = ''
try { $page = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 'http://127.0.0.1:8000/').Content } catch {}
if (-not $page) {
    if (-not $Quiet) { Write-Host 'Innoclique is not running.' }
    Pause-ForReading 4
    exit 0
}
if ($page -notmatch 'Innoclique') {
    Write-Host 'Port 8000 is used by another program, not by Innoclique: close that program first.' -ForegroundColor Yellow
    Pause-ForReading 6
    exit 1
}
if ($Quiet) { Write-Host 'Stopping the Innoclique server that is already running on port 8000...' }
for ($k = 0; $k -lt 8; $k++) {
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
    Write-Host 'The server could not be stopped. Restart the computer to stop it.' -ForegroundColor Red
    Pause-ForReading 8
    exit 1
}
if (-not $Quiet) { Write-Host 'Innoclique has stopped. Double-click "Start Innoclique.bat" to start it again.' -ForegroundColor Green }
Pause-ForReading 4
exit 0

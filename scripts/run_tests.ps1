# Runs every test of the project (the CAD vs Revit JavaScript tests and the server's Python tests) and writes
# the results to test_log.txt next to this script. Double-click "Run all tests.bat".
$root = Split-Path $PSScriptRoot -Parent
$log = Join-Path $PSScriptRoot 'test_log.txt'
# The first time: set the project up (Python 3.11 and the packages) so the tests can run.
& (Join-Path $PSScriptRoot 'setup_innoclique.ps1') -IfNeeded -NoPrompt
"Tests started $(Get-Date)" | Set-Content -LiteralPath $log -Encoding utf8
if (Get-Command node -ErrorAction SilentlyContinue) {
    Push-Location (Join-Path $root 'frontend\website-tests')
    foreach ($t in 'test_alignment_transform.js', 'test_registration.js', 'test_layer_selection.js', 'test_calibration.js',
                   'test_v29_precision.js', 'test_3d_blueprint.js') {
        "== node $t" | Add-Content -LiteralPath $log -Encoding utf8
        node $t *>&1 | Select-Object -Last 15 | Out-String | Add-Content -LiteralPath $log -Encoding utf8
        "exit code $LASTEXITCODE" | Add-Content -LiteralPath $log -Encoding utf8
    }
    Pop-Location
} else {
    'Node.js is not installed: the JavaScript tests were skipped' | Add-Content -LiteralPath $log -Encoding utf8
}
Push-Location (Join-Path $root 'backend')
'== python -m pytest tests (the old_tests folder holds old one-off checks that need data files that are not in the project)' | Add-Content -LiteralPath $log -Encoding utf8
& .\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider -rfE *>&1 | Out-String | Add-Content -LiteralPath $log -Encoding utf8
"pytest exit code $LASTEXITCODE" | Add-Content -LiteralPath $log -Encoding utf8
Pop-Location
"DONE $(Get-Date)" | Add-Content -LiteralPath $log -Encoding utf8

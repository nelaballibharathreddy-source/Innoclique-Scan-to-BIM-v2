# Packs the whole Innoclique project into one ZIP next to this script.
# Left out: what setup_innoclique.ps1 re-creates (.venv, node_modules, __pycache__)
# and the run-time data folder backend\data (uploaded drawings and generated
# project outputs, about 24 GB; the server re-creates the folder on start).
# From this scripts folder only the scripts go in (the launchers' PowerShell, Run all tests, Make Project Zip),
# not the older zips or the logs.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$root = Split-Path -Parent $PSScriptRoot
$name = Split-Path -Leaf $root
$out  = Join-Path $PSScriptRoot ('Innoclique-Merged_' + (Get-Date -Format 'yyyy-MM-dd') + '.zip')
$log  = Join-Path $PSScriptRoot 'zip_log.txt'
$skipDirNames = @('.venv', 'node_modules', '__pycache__')
$skipPaths    = @((Join-Path $root 'backend\data'))
# Run-time logs of this computer's server
$skipFiles    = @('server_log.txt', 'server_errors.txt', 'photo_support_install.log')
if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out -Force }
"Packing $root" | Set-Content -LiteralPath $log -Encoding UTF8
$script:count = 0; $script:bytes = 0; $script:failed = 0
$zip = [System.IO.Compression.ZipFile]::Open($out, [System.IO.Compression.ZipArchiveMode]::Create)
function Add-Folder([string]$dir) {
    foreach ($item in Get-ChildItem -LiteralPath $dir -Force) {
        if ($item.PSIsContainer) {
            if ($skipDirNames -contains $item.Name) { continue }
            if ($skipPaths -contains $item.FullName) { continue }
            Add-Folder $item.FullName
        } else {
            if ($item.DirectoryName -eq $PSScriptRoot -and @('.ps1', '.bat') -notcontains $item.Extension.ToLower()) { continue }
            if ($skipFiles -contains $item.Name) { continue }
            $rel = $name + '/' + $item.FullName.Substring($root.Length + 1).Replace('\', '/')
            try {
                [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $item.FullName, $rel, [System.IO.Compression.CompressionLevel]::Optimal)
                $script:count++; $script:bytes += $item.Length
            } catch {
                $script:failed++
                "SKIPPED $rel : $($_.Exception.Message)" | Add-Content -LiteralPath $log -Encoding UTF8
            }
        }
    }
}
try { Add-Folder $root } finally { $zip.Dispose() }
"Files: $script:count  Bytes: $script:bytes  Skipped: $script:failed" | Add-Content -LiteralPath $log -Encoding UTF8
"DONE" | Add-Content -LiteralPath $log -Encoding UTF8
Write-Host "Done: $out ($script:count files, $script:failed skipped)"
Start-Sleep -Seconds 5

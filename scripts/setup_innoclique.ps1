# Sets Innoclique up on this computer: Python 3.11, the server's packages (the exact tested versions), and the free
# ODA File Converter for DWG drawings. Safe to run again at any time (it repairs a broken setup).
#
# You normally do not run this yourself: pressing F5 in VS Code, "Start Innoclique.bat" and run_innoclique.ps1 run it
# the first time (and whenever the package list changes). To run it by hand, from PowerShell in the project folder:
#     powershell -ExecutionPolicy Bypass -File .\scripts\setup_innoclique.ps1
#
#   -IfNeeded   do nothing when the setup is already complete (used by the run scripts; takes a second)
#   -Repair     delete the Python environment (backend\.venv) and set it up again from scratch
#   -NoPrompt   do not ask questions (the DWG converter is then not installed)
#   -BuildPage  also rebuild the 3D model generator page from frontend\viewer-source (needs Node.js; normally not needed,
#               the built page comes with the project in frontend\website\3d)
param([switch]$IfNeeded, [switch]$Repair, [switch]$NoPrompt, [switch]$BuildPage)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is many times faster without its progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$root = Split-Path -Parent $PSScriptRoot   # the project folder (this script is in its scripts folder)
$backend = Join-Path $root 'backend'
$venv = Join-Path $backend '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$lock = Join-Path $backend 'requirements-lock.txt'
$marker = Join-Path $venv 'innoclique_setup.txt'

function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Fail($text) {
    Say ''
    Say $text 'Red'
    Say 'The setup did not finish. Fix the problem above and run it again (F5 in VS Code, or "Start Innoclique.bat").' 'Red'
    exit 1
}

function Get-LockHash {
    (Get-FileHash -LiteralPath $lock -Algorithm SHA256).Hash
}

# ---------------------------------------------------------------------------------------------------------------------
# Quick check: is the setup already complete and up to date?
# ---------------------------------------------------------------------------------------------------------------------
function Test-SetupComplete {
    if (-not (Test-Path -LiteralPath $venvPython) -or -not (Test-Path -LiteralPath $marker)) { return $false }
    $saved = (Get-Content -LiteralPath $marker -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($saved -ne (Get-LockHash)) { return $false }
    # The environment must still work (it breaks if the folder is copied to another computer or Python is removed).
    try { & $venvPython -c "import fastapi, uvicorn" 2>$null } catch { return $false }
    return ($LASTEXITCODE -eq 0)
}

if ($IfNeeded -and -not $Repair -and -not $BuildPage -and (Test-SetupComplete)) { exit 0 }

Say ''
Say '=== Innoclique setup ===' 'Cyan'
Say "Project folder: $root"

# Files unzipped from a downloaded ZIP carry Windows' "downloaded from the internet" mark, so every .bat file then asks
# "The publisher could not be verified. Run?" and Smart App Control is stricter with them. These are the project's own
# files: the mark is removed from them (the Python environment and the project data are left as they are).
Say 'Marking the project files as safe to run on this computer...'
Get-ChildItem -LiteralPath $root -Recurse -File -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notlike "$venv\*" -and $_.FullName -notlike (Join-Path $backend 'data\*') } |
    Unblock-File -ErrorAction SilentlyContinue

# ---------------------------------------------------------------------------------------------------------------------
# 1. Python 3.11
# ---------------------------------------------------------------------------------------------------------------------
function Test-Python311([string]$exe, [string[]]$pre) {
    if (-not $exe) { return $null }
    try {
        $out = @(& $exe @pre -c "import sys; print('%d.%d' % sys.version_info[:2]); print(sys.executable)" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $out.Count -ge 2 -and $out[0].Trim() -eq '3.11') { return $out[1].Trim() }
    } catch {}
    return $null
}

function Find-Python311 {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $p = Test-Python311 'py' @('-3.11'); if ($p) { return $p }
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
        (Join-Path $env:ProgramFiles 'Python311\python.exe'),
        'C:\Python311\python.exe'
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { $p = Test-Python311 $c @(); if ($p) { return $p } }
    }
    foreach ($name in 'python', 'python3') {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        # The python.exe in ...\WindowsApps is only a shortcut to the Microsoft Store: skip it.
        if ($cmd -and $cmd.Source -notmatch 'WindowsApps') { $p = Test-Python311 $cmd.Source @(); if ($p) { return $p } }
    }
    return $null
}

function Install-Python311 {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Say 'Installing Python 3.11 with winget (a minute or two)...'
        winget install --exact --id Python.Python.3.11 --scope user --silent --accept-package-agreements --accept-source-agreements
        $p = Find-Python311; if ($p) { return $p }
    }
    Say 'Downloading Python 3.11.9 from python.org...'
    $installer = Join-Path $env:TEMP 'python-3.11.9-amd64.exe'
    try {
        Invoke-WebRequest -UseBasicParsing 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe' -OutFile $installer
    } catch {
        return $null
    }
    Say 'Installing Python 3.11.9 for this user (no administrator rights needed)...'
    Start-Process -FilePath $installer -Wait -ArgumentList '/quiet', 'InstallAllUsers=0', 'PrependPath=0', 'Include_test=0',
        'Include_launcher=1', 'InstallLauncherAllUsers=0'
    return Find-Python311
}

$basePython = $null
$venvOk = $false
if ((Test-Path -LiteralPath $venvPython) -and -not $Repair) {
    $venvOk = [bool](Test-Python311 $venvPython @())
    if (-not $venvOk) { Say 'The Python environment (backend\.venv) is broken or not Python 3.11: it is made again.' 'Yellow' }
}
if (-not $venvOk) {
    $basePython = Find-Python311
    if (-not $basePython) {
        Say 'Python 3.11 is not installed on this computer.' 'Yellow'
        $basePython = Install-Python311
        if (-not $basePython) {
            Fail ('Python 3.11 could not be installed automatically. Install Python 3.11.9 from ' +
                  'https://www.python.org/downloads/release/python-3119/ ("Windows installer (64-bit)"), then run this again.')
        }
    }
    Say "Using Python 3.11: $basePython"
    if (Test-Path -LiteralPath $venv) {
        Say 'Removing the old Python environment...'
        Remove-Item -LiteralPath $venv -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $venv) { Fail 'The old environment (backend\.venv) could not be removed: stop Innoclique ("Stop Innoclique.bat") and close VS Code terminals that use it, then run this again.' }
    }
    Say 'Creating the Python environment (backend\.venv)...'
    & $basePython -m venv $venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) { Fail 'Creating the Python environment failed.' }
}

# ---------------------------------------------------------------------------------------------------------------------
# 2. The server's packages: the exact versions in requirements-lock.txt
# ---------------------------------------------------------------------------------------------------------------------
Say 'Installing the server packages (the first time this downloads about 300 MB and takes a few minutes)...'
& $venvPython -m pip install --disable-pip-version-check --quiet --upgrade pip
& $venvPython -m pip install --disable-pip-version-check -r $lock
if ($LASTEXITCODE -ne 0) {
    Say 'The tested package versions could not all be installed; installing the newest compatible ones instead...' 'Yellow'
    & $venvPython -m pip install --disable-pip-version-check -r (Join-Path $backend 'requirements-dev.txt') `
        -r (Join-Path $backend 'requirements-scan.txt') -r (Join-Path $backend 'requirements-photos.txt')
    if ($LASTEXITCODE -ne 0) { Fail 'Installing the server packages failed. Check the internet connection (pip needs pypi.org) and run this again.' }
}

# ---------------------------------------------------------------------------------------------------------------------
# 3. Check that everything loads (and fix a missing Microsoft Visual C++ runtime)
# ---------------------------------------------------------------------------------------------------------------------
Say 'Checking that the server and its packages load on this computer...'
Push-Location $backend
& $venvPython check_install.py
$check = $LASTEXITCODE
if ($check -eq 2) {
    Say 'A library needs the Microsoft Visual C++ runtime, which is missing on this computer. Installing it...' 'Yellow'
    $installed = $false
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --exact --id Microsoft.VCRedist.2015+.x64 --silent --accept-package-agreements --accept-source-agreements
        $installed = ($LASTEXITCODE -eq 0)
    }
    if (-not $installed) {
        $vc = Join-Path $env:TEMP 'vc_redist.x64.exe'
        try {
            Invoke-WebRequest -UseBasicParsing 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $vc
            Start-Process -FilePath $vc -ArgumentList '/install', '/passive', '/norestart' -Wait -Verb RunAs
        } catch { Say "  could not install it automatically: $_" 'Yellow' }
    }
    & $venvPython check_install.py
    $check = $LASTEXITCODE
}
Pop-Location
if ($check -eq 1 -or $check -eq 2) {
    Fail 'A package the server needs did not load (see the list above). Run this again with -Repair to set it up from scratch.'
}
if ($check -eq 3) {
    Say 'Windows Smart App Control blocked an optional library: the server starts, but that feature (see the list) is off.' 'Yellow'
}

# ---------------------------------------------------------------------------------------------------------------------
# 4. The free ODA File Converter, needed to read DWG drawings (DXF, PDF and IFC do not need it)
# ---------------------------------------------------------------------------------------------------------------------
function Find-Oda {
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $base) { continue }
        $found = Get-ChildItem -Path (Join-Path $base 'ODA') -Filter 'ODAFileConverter.exe' -Recurse -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

$oda = Find-Oda
if ($oda) {
    Say "DWG converter found: $oda"
} else {
    Say ''
    Say 'The free ODA File Converter is not installed. Innoclique needs it only for DWG drawings (DXF, PDF and IFC work without it).' 'Yellow'
    $answer = 'n'
    if (-not $NoPrompt) { $answer = Read-Host 'Download and install it now from opendesign.com? Windows will ask for permission [Y/n]' }
    if ($answer -eq '' -or $answer -match '^[yY]') {
        $msi = Join-Path $env:TEMP 'ODAFileConverter_QT6_vc16_amd64dll.msi'
        try {
            Invoke-WebRequest -UseBasicParsing 'https://www.opendesign.com/guestfiles/get?filename=ODAFileConverter_QT6_vc16_amd64dll.msi' -OutFile $msi
            $head = [IO.File]::ReadAllBytes($msi)[0..3]
            if (-not ($head[0] -eq 0xD0 -and $head[1] -eq 0xCF -and $head[2] -eq 0x11 -and $head[3] -eq 0xE0)) { throw 'the download is not an installer' }
            Start-Process -FilePath 'msiexec.exe' -ArgumentList '/i', "`"$msi`"", '/passive' -Wait -Verb RunAs
        } catch {
            Say "  The automatic download did not work ($_)." 'Yellow'
        }
        $oda = Find-Oda
    }
    if ($oda) { Say "DWG converter installed: $oda" 'Green' }
    else { Say 'DWG drawings need it: install it later from https://www.opendesign.com/guestfiles/oda_file_converter (or save DWGs as DXF).' 'Yellow' }
}

# ---------------------------------------------------------------------------------------------------------------------
# 5. The 3D model generator page: comes built in frontend\website\3d; rebuilt only when asked (-BuildPage) or missing
# ---------------------------------------------------------------------------------------------------------------------
if ($BuildPage -or -not (Test-Path -LiteralPath (Join-Path $root 'frontend\website\3d\index.html'))) {
    if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { Fail 'Building the 3D page needs Node.js 18 or newer: install it from https://nodejs.org/ and run this again.' }
    Push-Location (Join-Path $root 'frontend\viewer-source')
    npm ci
    if ($LASTEXITCODE -eq 0) { npm run build }
    $built = ($LASTEXITCODE -eq 0)
    Pop-Location
    if (-not $built) { Fail 'Building the 3D model generator page failed.' }
}

# Done: remember which package list this environment was set up with.
Set-Content -LiteralPath $marker -Value (Get-LockHash) -Encoding ascii
Say ''
Say 'Setup complete.' 'Green'
exit 0

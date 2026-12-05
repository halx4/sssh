<#
.SYNOPSIS
    Build sssh (super-ssh) as Windows executables.

.DESCRIPTION
    Creates .venv if it is missing, installs the build tool (PyInstaller) into it, and builds
    one or both of:

      standalone  dist\sssh.exe
                  One self-contained file, simplest to hand out. It unpacks itself to a
                  temporary folder on every start (about 3 s instead of 1), which also happens
                  each time PuTTY starts it in helper mode.
      folder      dist\sssh\sssh.exe + its _internal folder, zipped as
                  dist\sssh-<version>.zip
                  A small exe that needs the _internal folder next to it. Starts faster and
                  trips antivirus less often.

    Run from the project folder:
        powershell -ExecutionPolicy Bypass -File .\build.ps1                  (both)
        powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target OneFile  (standalone only)
        powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target Folder   (folder only)
#>
param(
    [ValidateSet('Both', 'OneFile', 'Folder')]
    [string]$Target = 'Both'
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$name = 'sssh'
$python = '.\.venv\Scripts\python.exe'

if (Get-Process -Name $name -ErrorAction SilentlyContinue) {
    throw "$name.exe is running and locks its files. Close it, then run the build again."
}

if (-not (Test-Path $python)) {
    Write-Host 'Creating .venv ...'
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create .venv. Is Python 3.11+ installed and on PATH?' }
}

Write-Host 'Installing build requirements ...'
& $python -m pip install --disable-pip-version-check --quiet -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }

$version = (& $python -c "import src; print(src.__version__)").Trim()

function Invoke-Build([string]$layout, [string]$label) {
    Write-Host "Building $name $version ($label) ..."
    # --windowed: no console window behind the app.
    # --icon: the icon Explorer and the taskbar show for the exe.
    # --add-data: bundle the MIT license inside the build, as the license requires, and the icon
    #             again so the app can also use it for its window (see gui.run).
    & $python -m PyInstaller run.py `
        --name $name `
        $layout `
        --windowed `
        --icon 'assets\sssh.ico' `
        --add-data 'LICENSE;.' `
        --add-data 'assets\sssh.ico;assets' `
        --noconfirm `
        --clean `
        --log-level WARN
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($label)." }
}

function New-FolderZip([string]$source, [string]$target) {
    # Zip with .NET directly: it reads files that other programs (e.g. the virus scanner checking
    # the new build) also have open, which Compress-Archive does not. Entry names use '/' as the
    # zip standard requires (Windows PowerShell's ZipFile.CreateFromDirectory writes '\').
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::Open($target, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($file in Get-ChildItem $source -Recurse -File) {
            $entryName = "$name/" + $file.FullName.Substring($source.Length + 1).Replace('\', '/')
            $entry = $archive.CreateEntry($entryName, [System.IO.Compression.CompressionLevel]::Optimal)
            $entry.LastWriteTime = $file.LastWriteTime
            $in = [System.IO.File]::Open($file.FullName, 'Open', 'Read', 'ReadWrite')
            $out = $entry.Open()
            try { $in.CopyTo($out) } finally { $out.Dispose(); $in.Dispose() }
        }
    } finally {
        $archive.Dispose()
    }
}

$results = @()

if ($Target -in 'Both', 'OneFile') {
    Invoke-Build '--onefile' 'standalone exe'
    $exe = Get-Item "dist\$name.exe"
    $results += "  dist\$name.exe   ({0:N1} MB, standalone: hand out this one file)" -f ($exe.Length / 1MB)
}

if ($Target -in 'Both', 'Folder') {
    Invoke-Build '--onedir' 'folder'
    # also next to the exe, where users see it (the bundled copy sits in _internal)
    Copy-Item LICENSE "dist\$name\LICENSE"
    $source = Join-Path $PSScriptRoot "dist\$name"
    $zip = Join-Path $PSScriptRoot "dist\$name-$version.zip"
    if (Test-Path $zip) { Remove-Item $zip }
    for ($attempt = 1; ; $attempt++) {  # retry in case a virus scan still holds a new file
        try {
            New-FolderZip $source $zip
            break
        } catch {
            if (Test-Path $zip) { Remove-Item $zip }
            if ($attempt -ge 5) { throw "Could not zip dist\${name}: $($_.Exception.Message)" }
            Write-Host 'A file is still in use (probably being scanned); retrying in 3 seconds ...'
            Start-Sleep -Seconds 3
        }
    }
    $small = Get-Item "dist\$name\$name.exe"
    $results += "  dist\$name\$name.exe   ({0:N1} MB, needs the _internal folder next to it; LICENSE alongside)" -f ($small.Length / 1MB)
    $results += "  dist\$name-$version.zip   ({0:N1} MB, that folder zipped: hand out this file)" -f ((Get-Item $zip).Length / 1MB)
}

Write-Host ''
Write-Host 'Done:'
$results | ForEach-Object { Write-Host $_ }

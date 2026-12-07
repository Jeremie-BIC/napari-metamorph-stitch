# Creates an isolated environment (.venv) in this folder, installs napari + the
# plugin, and puts a "napari MetaMorph" shortcut on the desktop.
#
# Usage:  .\install.ps1                  tested versions (recommended)
#         .\install.ps1 -Latest          latest available versions
#         .\install.ps1 -Python C:\Path\to\python.exe
#         .\install.ps1 -NoShortcut
param(
    [switch]$Latest,
    [string]$Python = "",
    [switch]$NoShortcut
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}

# --- pick a regular (non free-threaded) Python >= 3.10 -----------------------
$check = "import sys, sysconfig; ok = sys.version_info >= (3, 10) and not sysconfig.get_config_var('Py_GIL_DISABLED'); print(sys.executable); sys.exit(0 if ok else 1)"
$candidates = @()
if ($Python) { $candidates += ,@($Python) }
$candidates += ,@("python")
foreach ($v in "3.14", "3.13", "3.12", "3.11", "3.10") { $candidates += ,@("py", "-$v") }

$base = $null
foreach ($c in $candidates) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $args_ = @()
    if ($c.Count -gt 1) { $args_ += $c[1..($c.Count - 1)] }
    $exe = & $c[0] @args_ -c $check 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $base = $exe.Trim(); break }
}
if (-not $base) { throw "No suitable Python found (need >= 3.10, not free-threaded). Install one from python.org or pass -Python <path>." }
Write-Host "Using Python: $base"

# --- environment ---------------------------------------------------------------
Invoke-Checked $base @("-m", "venv", ".venv")
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Invoke-Checked $venvPy @("-m", "pip", "install", "--upgrade", "pip")
if ($Latest) {
    Invoke-Checked $venvPy @("-m", "pip", "install", "napari[pyside6]")
} else {
    Invoke-Checked $venvPy @("-m", "pip", "install", "-r", "requirements.lock.txt")
}
Invoke-Checked $venvPy @("-m", "pip", "install", "-e", ".")

if (-not $NoShortcut) { & (Join-Path $PSScriptRoot "create_shortcut.ps1") }

Write-Host ""
Write-Host "Done. Start napari from the desktop shortcut, lancer_napari.bat, or .venv\Scripts\napari.exe"

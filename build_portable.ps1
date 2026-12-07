# Builds a self-contained, movable folder with Python, napari and the plugin.
# Copy that folder anywhere (other PC, USB drive, network share, another
# Windows session) and double-click "napari MetaMorph.bat": nothing to install.
#
# Requires the .venv made by install.ps1 on this PC (its packages are reused).
# Usage:  .\build_portable.ps1                     -> ..\napari-metamorph-portable
#         .\build_portable.ps1 -Dest D:\napari-portable
param([string]$Dest = "")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not $Dest) { $Dest = Join-Path (Split-Path $PSScriptRoot -Parent) "napari-metamorph-portable" }

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}
function Copy-Tree {  # robocopy: exit codes < 8 mean success
    param([string]$From, [string]$To, [string[]]$Extra)
    & robocopy $From $To /E /NFL /NDL /NJH /NJS /NP /R:1 /W:1 @Extra | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE): $From -> $To" }
}

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { throw "Run install.ps1 first (.venv not found)." }
$base = (& $venvPy -c "import sys; print(sys.base_prefix)").Trim()
if (Test-Path $Dest) { throw "$Dest already exists: delete it or choose another -Dest." }
$py = Join-Path $Dest "python"
Write-Host "Base Python: $base"
Write-Host "Building:    $Dest"

# 1. Python runtime (regular build only: no debug, no free-threaded, no tests)
Copy-Tree $base $py @(
    "/XD", (Join-Path $base "Lib\site-packages"), (Join-Path $base "Lib\test"),
           (Join-Path $base "Scripts"), (Join-Path $base "Doc"), (Join-Path $base "include"),
           (Join-Path $base "libs"), "__pycache__",
    "/XF", "*.pdb", "*_d.exe", "*_d.dll", "*_d.pyd", "*t.exe", "*t.dll", "*t_d.*", "*.cp314t-*", "NEWS.txt")
# free-threaded launchers have names like python3.14t.exe / python314t.dll: make sure they are gone
Get-ChildItem $py -File | Where-Object { $_.Name -match '3\.14t|314t|3t\.dll' } | Remove-Item -Force

# 2. Packages from the tested .venv (napari, Qt, numpy, ...)
$site = Join-Path $py "Lib\site-packages"
Copy-Tree (Join-Path $PSScriptRoot ".venv\Lib\site-packages") $site @("/XD", "__pycache__")
# drop the editable (development) install of the plugin, installed for real below
Get-ChildItem $site -Force | Where-Object {
    $_.Name -like "__editable__*napari_metamorph_stitch*" -or $_.Name -like "napari_metamorph_stitch-*.dist-info"
} | Remove-Item -Recurse -Force

# 3. The plugin itself, as a regular package
$wheelDir = Join-Path $PSScriptRoot "build\wheel"
if (Test-Path $wheelDir) { Remove-Item $wheelDir -Recurse -Force }
Invoke-Checked $venvPy @("-m", "pip", "wheel", ".", "--no-deps", "-q", "-w", $wheelDir)
$wheel = (Get-ChildItem $wheelDir -Filter "napari_metamorph_stitch-*.whl" | Select-Object -First 1).FullName
$portPy = Join-Path $py "python.exe"
Invoke-Checked $portPy @("-m", "pip", "install", "--no-deps", "--no-index", "--no-warn-script-location", "-q", $wheel)

# 4. Launchers
Copy-Item (Join-Path $PSScriptRoot "launch_napari.pyw") $Dest
Set-Content -Path (Join-Path $Dest "napari MetaMorph.bat") -Encoding ascii -Value @'
@echo off
start "" "%~dp0python\pythonw.exe" "%~dp0launch_napari.pyw"
'@
Set-Content -Path (Join-Path $Dest "create_desktop_shortcut.bat") -Encoding ascii -Value @'
@echo off
rem Puts a "napari MetaMorph" shortcut on this user's desktop, pointing to this folder.
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$r='%~dp0'.TrimEnd('\'); $s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\napari MetaMorph.lnk'); $s.TargetPath=$r+'\python\pythonw.exe'; $s.Arguments='\"'+$r+'\launch_napari.pyw\"'; $s.WorkingDirectory=$r; $ico=$r+'\python\Lib\site-packages\napari\resources\icon.ico'; if (Test-Path $ico) { $s.IconLocation=$ico+',0' }; $s.Save(); Write-Host 'Shortcut created on the desktop.'"
pause
'@
Set-Content -Path (Join-Path $Dest "README.txt") -Encoding utf8 -Value @"
napari + MetaMorph Stitcher - portable

Nothing to install. This folder can be moved or copied anywhere
(other PC, other Windows session, USB drive, network share).

- Start:             double-click "napari MetaMorph.bat"
- Desktop shortcut:  double-click "create_desktop_shortcut.bat"
                     (once per PC / per user, and again if the folder is moved)
- Startup problems:  see napari_launch.log in this folder

Requires Windows 10/11 64-bit. Built from
https://github.com/Jeremie-BIC/napari-metamorph-stitch
"@

# 5. Smoke test with the portable Python
Invoke-Checked $portPy @("-c", "import napari, napari_metamorph_stitch, npe2, h5py; pm = npe2.PluginManager.instance(); pm.discover(); assert 'napari-metamorph-stitch' in pm._manifests, 'plugin not found'; print('napari', napari.__version__, '+ plugin OK')")
$size = [math]::Round(((Get-ChildItem $Dest -Recurse -File | Measure-Object Length -Sum).Sum / 1GB), 2)
Write-Host "Portable folder ready ($size GB): $Dest"

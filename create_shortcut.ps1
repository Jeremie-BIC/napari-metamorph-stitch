# Puts a "napari MetaMorph" shortcut on the desktop that starts napari from this
# folder's .venv (no console window).
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) { throw "Run install.ps1 first (.venv not found)." }

$icon = & (Join-Path $root ".venv\Scripts\python.exe") -c "import napari, pathlib; p = pathlib.Path(napari.__file__).parent / 'resources' / 'icon.ico'; print(p if p.exists() else '')"

$desktop = [Environment]::GetFolderPath("Desktop")
$lnk = Join-Path $desktop "napari MetaMorph.lnk"
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($lnk)
$s.TargetPath = $pythonw
$s.Arguments = "`"$(Join-Path $root 'launch_napari.pyw')`""
$s.WorkingDirectory = $root
$s.Description = "napari + MetaMorph Stitcher"
if ($icon) { $s.IconLocation = "$($icon.Trim()),0" }
$s.Save()
Write-Host "Shortcut created: $lnk"

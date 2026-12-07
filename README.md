# napari-metamorph-stitch

A [napari](https://napari.org) plugin to stitch MetaMorph multi-position acquisitions
("Scan Slide", `.scan` / `.nd` files + MetaSeries TIFFs), including multichannel
Z-stacks.

## Installation

### Option 1 – isolated, reproducible environment (recommended)

Requirements: Python ≥ 3.10 (tested with 3.14) and git.

```powershell
git clone https://github.com/Jeremie-BIC/napari-metamorph-stitch.git
cd napari-metamorph-stitch
.\install.ps1
```

`install.ps1`:
- picks a regular Python ≥ 3.10 (free-threaded builds such as 3.13t/3.14t are
  skipped, as they are not supported by Qt), or use `-Python C:\path\to\python.exe`
  to force one;
- creates a `.venv` environment inside the folder and installs the tested versions
  (`requirements.lock.txt`), or the latest ones with `-Latest`;
- creates a **napari MetaMorph** shortcut on the desktop (`-NoShortcut` to skip it;
  `.\create_shortcut.ps1` to recreate it).

Then start napari from the desktop shortcut, or double-click `lancer_napari.bat`.
If napari fails to start from the shortcut, see `napari_launch.log`.

> If PowerShell refuses to run the script:
> `powershell -ExecutionPolicy Bypass -File .\install.ps1`

### Option 2 – into an existing Python / environment

```powershell
pip install git+https://github.com/Jeremie-BIC/napari-metamorph-stitch.git
```

## Usage

- In napari: **Plugins → MetaMorph Stitcher**, select the `.scan`/`.nd` file, click
  **Assembler** (stitch), then optionally **Exporter en OME-TIFF…** (export).
- Or drag and drop the `.scan`/`.nd` file onto napari (default settings).

Panel options (the interface is in French):

| Option | Purpose |
|---|---|
| Orientation platine | stage → image axis mapping (Auto = detected from the overlaps) |
| Recaler sur les recouvrements | refine stage positions by image registration of the overlaps |
| Canal de recalage | channel used for registration (the most structured one works best) |
| Pas en Z pour la MIP | use only one plane out of N for the registration projection (faster) |
| Fusion | blending: `linear` (feathering), `average`, `max`, `overwrite` |
| Résultat | output: lazy 3D stack (computed plane by plane) or 2D MIP |

## How it works

1. Stage positions are read from each TIFF (`stage-position-x/y`, µm) and converted
   to pixels (`spatial-calibration-x`). With MetaMorph + a Leica stage, the X axis is
   inverted.
2. Neighbouring tile pairs are registered (phase correlation + NCC) on the maximum
   intensity projection of the chosen channel; unreliable links (NCC < 0.3) are
   rejected.
3. The stage → camera correction (small rotation / scale) is learned from the good
   links, followed by a global least-squares optimisation. Empty tiles are still
   placed correctly.
4. Tiles are fused with linear blending, plane by plane, on demand (dask).
5. Export to OME-TIFF (BigTIFF, CZYX) with the calibration in µm.

The "Overview" position (different calibration) is ignored automatically.

## License

BSD-3-Clause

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

### Option 2 – portable folder, nothing to install

On a PC where option 1 is installed, build a self-contained folder (Python, napari,
Qt and the plugin, ~1 GB):

```powershell
.\build_portable.ps1                      # -> ..\napari-metamorph-portable
.\build_portable.ps1 -Dest E:\napari-portable
```

Copy that folder anywhere (other PC, other Windows session, USB drive, network
share) and double-click **`napari MetaMorph.bat`**: no Python, no admin rights, no
internet needed (Windows 10/11 64-bit). `create_desktop_shortcut.bat` adds a desktop
shortcut for the current user. Rebuild the folder to update the plugin.

### Option 3 – into an existing Python / environment

```powershell
pip install git+https://github.com/Jeremie-BIC/napari-metamorph-stitch.git
```

## Usage

- In napari: **Plugins → MetaMorph Stitcher**, select the `.scan`/`.nd` file: it is
  stitched automatically. Change settings in **Advanced settings** and click
  **Stitch** to redo it, then optionally **Export (Imaris .ims / OME-TIFF)...**
- Or drag and drop the `.scan`/`.nd` file onto napari: it opens the same panel and
  stitches the file with the panel's current settings.

A file chosen while a stitch or an export is running is opened when it finishes.
The panel shows the current step, a progress bar and a log; errors are reported
there and in a napari notification.

The defaults suit MetaMorph Scan Slide data, so the expert settings below are in a
collapsed **Advanced settings** section:

| Option | Purpose |
|---|---|
| Stage orientation | stage → image axis mapping. Auto (default) reads it from the MetaMorph `RowN_ColM` tile labels, and falls back to detecting it from the overlaps |
| Refine with overlap registration | correct stage positions by registering the overlaps |
| Registration channel | channel used for registration (488 nm by default when present) |
| Z step for registration MIP | use one plane out of N for the registration projection (faster) |
| Max correction (px) | largest correction allowed relative to the stage positions |
| Correct uneven illumination (flat-field) | on by default, see below |
| Blending | how overlaps are fused (see below) |
| Output | see below |

**Output**

| Output | When to use it |
|---|---|
| 3D stack in RAM (fast scrolling) | default; the whole stack is fused in parallel (a few seconds), Z scrolling is instant. Needs RAM ≈ size of the stitched stack (the panel switches to lazy if it does not fit). |
| 3D stack, lazy (low memory) | planes are fused on demand while scrolling, with a cache and prefetching of neighbouring planes. |
| 2D max projection | quick overview. |

**Blending**

| Mode | What it does |
|---|---|
| `linear` (recommended) | in overlaps, each tile's weight decreases linearly towards its edge: smooth, seamless transitions. |
| `average` | plain mean of the overlapping tiles: seams may show if illumination differs. |
| `max` | brightest value wins: can help with sparse bright structures, but raises the background in overlaps. |
| `overwrite` | no blending, the last tile covers the previous ones: raw pixels, useful to check the alignment. |

**Flat-field correction**

Spinning-disk illumination is usually brighter in the centre (or on one side) of the
field, which shows as dark bands along tile edges in the mosaic. The illumination
profile of each channel is estimated from the tiles themselves (no reference image
needed): per-pixel median over all tiles and a subset of planes, using only pixels
that contain sample, then fitted by a smooth 2D polynomial. Each tile is corrected as
`(raw - dark) / flat + dark`, so intensities stay on the same scale as the raw data.
The log reports the estimated profile (corner / centre ratio) for each channel.

Notes: dim corners are amplified, and their noise with them; with very sparse
samples (little tissue in the overlaps) the estimate is less reliable, in that case
compare with the correction switched off.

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
4. Fusion: the mosaic is cut along tile edges; areas covered by one tile are plain
   copies and only the overlap strips are blended, with precomputed weights. Tiles
   are read through memory mapping (uncompressed MetaMorph TIFFs), so planes are
   fused in parallel.
5. Optional flat-field correction of each tile before fusion (see above).
6. Export, with the calibration in µm, to:
   - **Imaris `.ims`** (HDF5, Imaris 5.5 format): multi-resolution pyramid, histograms,
     channel names/colours/contrast and thumbnail, gzip-compressed in parallel. Opens
     directly in Imaris (checked with Imaris 11: voxels read back identical).
     Full test stack (3 × 143 × 3367²): ~1.5 min, 3.7 GB.
   - **OME-TIFF** (BigTIFF, CZYX), readable by Fiji, QuPath, napari...

The "Overview" position (different calibration) is ignored automatically.

## License

BSD-3-Clause

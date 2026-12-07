"""Export of the stitched mosaic to Imaris .ims (HDF5, Imaris 5.5 file format).

The file holds a multi-resolution pyramid (each level halves X/Y, and Z while
the Z voxel stays smaller than the X/Y voxel), a 256-bin histogram per channel
and level, channel names/colours/contrast and a thumbnail, so that Imaris opens
it directly without converting.

Planes are fused one by one and streamed into the pyramid, so the whole stack
never needs to be in memory.
"""

from __future__ import annotations

import math
import os
import re
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import numpy as np

from .metamorph_io import _prop, wavelength_colormap
from .stitching import Fuser, _read_tiles

_COLORS = {
    "magenta": (1, 0, 1), "red": (1, 0, 0), "green": (0, 1, 0), "blue": (0, 0, 1),
    "yellow": (1, 1, 0), "gray": (1, 1, 1),
}


def _s(value) -> np.ndarray:
    """Imaris stores attributes as arrays of single characters."""
    return np.frombuffer(str(value).encode("ascii", "replace"), dtype="|S1")


def _set(obj, **attrs):
    for k, v in attrs.items():
        obj.attrs[k] = _s(v)


def pyramid_levels(shape_zyx, voxel_zyx, max_bytes=1 << 20):
    """[(shape, voxel, z_downsampled_from_previous)] for each resolution level.

    Same rules as Imaris' own converter (checked against ImarisConvert 11):
    X/Y are halved (rounded down) at each level, Z only once doubling the Z
    voxel keeps it no larger than the current X/Y voxel; levels are added
    until one fits in 1 MiB.
    """
    levels = [(tuple(shape_zyx), tuple(voxel_zyx), False)]
    while True:
        (z, y, x), (dz, dy, dx), _ = levels[-1]
        if z * y * x * 2 <= max_bytes or min(y, x) < 2:
            break
        zdown = z > 1 and 2 * dz <= dx
        nz, ndz = (z // 2, dz * 2) if zdown else (z, dz)
        levels.append(((nz, y // 2, x // 2), (ndz, dy * 2, dx * 2), zdown))
    return levels


def chunk_shape(level_shape_zyx):
    """~1 MiB chunks like Imaris: thin and wide for big planes, cubic otherwise."""
    _, y, x = level_shape_zyx
    return (8, 256, 256) if min(y, x) >= 1024 else (32, 128, 128)


def _bin2(plane: np.ndarray) -> np.ndarray:
    """2x2 mean in X/Y (an odd last row/column is dropped, as sizes round down), float32."""
    h, w = plane.shape[0] // 2 * 2, plane.shape[1] // 2 * 2
    p = plane[:h, :w].astype(np.float32)
    return 0.25 * (p[0::2, 0::2] + p[1::2, 0::2] + p[0::2, 1::2] + p[1::2, 1::2])


def _to_u16(p: np.ndarray) -> np.ndarray:
    # truncation, like Imaris' own downsampling
    return np.clip(np.floor(p), 0, 65535).astype(np.uint16)


class _ChannelPyramid:
    """Streams planes of one channel into all resolution levels."""

    def __init__(self, datasets, levels, chunk_z, pool=None, level=2):
        self.pool = pool  # thread pool for parallel compression (None: let h5py write)
        self.level = level
        self.ds = datasets
        self.levels = levels
        self.chunk_z = chunk_z
        self.slab = [[] for _ in levels]
        self.z_written = [0] * len(levels)
        self.pending = [None] * len(levels)  # waiting plane for Z pairing
        self.hist = [np.zeros(65536, np.int64) for _ in levels]

    def push(self, level: int, plane: np.ndarray):
        plane = plane if plane.dtype == np.uint16 else _to_u16(plane)
        self.hist[level] += np.bincount(plane.ravel(), minlength=65536)
        self.slab[level].append(plane)
        if len(self.slab[level]) == self.chunk_z[level]:
            self._flush_slab(level)
        nxt = level + 1
        if nxt < len(self.levels):
            small = _bin2(plane)
            if self.levels[nxt][2]:  # Z is halved at the next level
                if self.pending[nxt] is None:
                    self.pending[nxt] = small
                else:
                    self.push(nxt, 0.5 * (self.pending[nxt] + small))
                    self.pending[nxt] = None
            else:
                self.push(nxt, small)

    def _flush_slab(self, level: int):
        if not self.slab[level]:
            return
        block = np.stack(self.slab[level])
        z0 = self.z_written[level]
        ds = self.ds[level]
        if self.pool is None:
            ds[z0 : z0 + len(block), : block.shape[1], : block.shape[2]] = block
        else:
            # Compress chunks in parallel (zlib releases the GIL) and write them
            # as-is: h5py would otherwise gzip everything on a single thread.
            cz, cy, cx = ds.chunks
            padded = np.zeros((cz, ds.shape[1], ds.shape[2]), np.uint16)
            padded[: len(block), : block.shape[1], : block.shape[2]] = block
            offsets = [(z0, y, x) for y in range(0, ds.shape[1], cy) for x in range(0, ds.shape[2], cx)]

            def comp(off):
                _, y, x = off
                return off, zlib.compress(np.ascontiguousarray(padded[:, y : y + cy, x : x + cx]).tobytes(),
                                          self.level)

            for off, data in self.pool.map(comp, offsets):
                ds.id.write_direct_chunk(off, data)
        self.z_written[level] += len(block)
        self.slab[level] = []

    def finish(self):
        # an odd last plane waiting for Z pairing is dropped (Z sizes round down)
        for level in range(len(self.levels)):
            self._flush_slab(level)


def _acquisition_time(acq) -> str:
    try:
        import tifffile

        t = next(iter(acq.tiles[min(acq.tiles)].values()))
        with tifffile.TiffFile(t.path) as tf:
            v = _prop(tf.pages[0].description or "", "acquisition-time-local")
        m = re.match(r"(\d{4})(\d{2})(\d{2}) (\d{2}:\d{2}:\d{2}(?:\.\d+)?)", v or "")
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}"
    except Exception:  # noqa: BLE001
        pass
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.000")


def _hist(h65536: np.ndarray, nbins: int, cap: bool = False):
    """Rebin a full 16-bit histogram on [min, max].

    ``cap``: at most ``nbins`` bins but no more than one per grey value
    (Imaris' Histogram1024); otherwise exactly ``nbins`` (Histogram).
    """
    nz = np.flatnonzero(h65536)
    if len(nz) == 0:
        return np.zeros(nbins, np.uint64), 0.0, 0.0
    lo, hi = int(nz[0]), int(nz[-1])
    n = min(nbins, hi - lo + 1) if cap else nbins
    edges = np.linspace(lo, hi + 1, n + 1)
    idx = np.clip(np.searchsorted(edges, np.arange(lo, hi + 1), side="right") - 1, 0, n - 1)
    h = np.zeros(n, np.uint64)
    np.add.at(h, idx, h65536[lo : hi + 1].astype(np.uint64))
    return h, float(lo), float(hi)


def _percentile_from_hist(h65536, q):
    c = np.cumsum(h65536)
    return float(np.searchsorted(c, q / 100 * c[-1]))


def export_ims(path, acq, placement, reader, mode="linear", flat=None, channels=None,
               progress=None, compression: int | None = 2, workers: int = 8):
    """Write the (C, Z, Y, X) mosaic to an Imaris .ims file."""
    import h5py
    from skimage.transform import resize

    channels = channels or sorted(acq.tiles)
    Hm, Wm = placement.mosaic_shape
    nz = acq.n_planes
    px, dz = acq.pixel_size, acq.z_step
    levels = pyramid_levels((nz, Hm, Wm), (dz, px, px))
    fuser = Fuser(placement, mode)
    paths = {w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in channels}
    total = len(channels) * nz
    done = 0

    # level used for the thumbnail: the smallest one still >= 256 px
    thumb_level = max(i for i, (s, _, _) in enumerate(levels) if max(s[1:]) >= 256) if max(Hm, Wm) >= 256 else 0

    zpool = ThreadPoolExecutor(max_workers=min(32, os.cpu_count() or 4))
    with zpool, h5py.File(path, "w") as f:
        f.attrs["NumberOfDataSets"] = np.array([1], np.uint32)
        _set(f, DataSetDirectoryName="DataSet", DataSetInfoDirectoryName="DataSetInfo",
             ImarisDataSet="ImarisDataSet", ImarisVersion="5.5.0", ThumbnailDirectoryName="Thumbnail")

        info = f.create_group("DataSetInfo")
        _set(info.create_group("ImarisDataSet"), Creator="napari-metamorph-stitch",
             NumberOfImages="1", Version="11.0.0")
        _set(info.create_group("Imaris"), Version="11.0.0")
        rec = _acquisition_time(acq)
        _set(info.create_group("Image"),
             X=Wm, Y=Hm, Z=nz, Unit="um", Noc=len(channels),
             ExtMin0=0, ExtMin1=0, ExtMin2=0,
             ExtMax0=f"{Wm * px:.4f}", ExtMax1=f"{Hm * px:.4f}", ExtMax2=f"{nz * dz:.4f}",
             Name=acq.nd_path.stem, Description="Stitched with napari-metamorph-stitch",
             RecordingDate=rec, ID="Image:0",
             ResampleDimensionX="true", ResampleDimensionY="true", ResampleDimensionZ="true")
        _set(info.create_group("TimeInfo"), DatasetTimePoints="1", FileTimePoints="1", TimePoint1=rec)
        _set(info.create_group("Log"), Entries="0")

        thumbs = []
        for ci, w in enumerate(channels):
            # datasets of every level for this channel
            dsets, chunk_z = [], []
            for li, ((z, y, x), _, _) in enumerate(levels):
                cz, cy, cx = chunk_shape((z, y, x))
                shape = (math.ceil(z / cz) * cz, math.ceil(y / cy) * cy, math.ceil(x / cx) * cx)
                g = f.require_group(f"DataSet/ResolutionLevel {li}/TimePoint 0/Channel {ci}")
                ds = g.create_dataset(
                    "Data", shape=shape, dtype=np.uint16, chunks=(cz, cy, cx),
                    compression="gzip" if compression else None,
                    compression_opts=compression if compression else None,
                )
                _set(g, ImageSizeX=x, ImageSizeY=y, ImageSizeZ=z)
                dsets.append(ds)
                chunk_z.append(cz)

            pyr = _ChannelPyramid(dsets, levels, chunk_z, zpool if compression else None, compression or 0)
            ff = (flat or {}).get(w)
            thumb_mip = None
            # thumbnail: running max of the thumbnail level, captured via a hook
            orig_push = pyr.push

            def push(level, plane, _orig=orig_push):
                nonlocal thumb_mip
                if level == thumb_level:
                    p = plane if plane.dtype == np.uint16 else _to_u16(plane)
                    thumb_mip = p.copy() if thumb_mip is None else np.maximum(thumb_mip, p, out=thumb_mip)
                _orig(level, plane)

            pyr.push = push

            def fuse(z):
                return fuser(_read_tiles(reader, paths[w], z, ff), np.uint16)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                for z0 in range(0, nz, workers * 2):  # bounded look-ahead
                    for plane in pool.map(fuse, range(z0, min(nz, z0 + workers * 2))):
                        pyr.push(0, plane)
                        done += 1
                        if progress:
                            progress(done, total)
            pyr.finish()

            for li in range(len(levels)):
                # Both histograms are needed: without Histogram1024 Imaris
                # recomputes it on opening by reading the whole file (slow).
                g = f[f"DataSet/ResolutionLevel {li}/TimePoint 0/Channel {ci}"]
                h, lo, hi = _hist(pyr.hist[li], 256)
                g.create_dataset("Histogram", data=h)
                h1k, lo1k, hi1k = _hist(pyr.hist[li], 1024, cap=True)
                g.create_dataset("Histogram1024", data=h1k)
                _set(g, HistogramMin=f"{lo:.3f}", HistogramMax=f"{hi:.3f}",
                     HistogramMin1024=f"{lo1k:.3f}", HistogramMax1024=f"{hi1k:.3f}")

            name = acq.wavelengths[w - 1]
            r, gg, b = _COLORS.get(wavelength_colormap(name), (1, 1, 1))
            cmin = _percentile_from_hist(pyr.hist[0], 0.5)
            cmax = max(_percentile_from_hist(pyr.hist[0], 99.9), cmin + 1)
            _set(info.create_group(f"Channel {ci}"),
                 Name=name, Description=f"MetaMorph {name}", ID=f"Channel:0:{ci}", SamplesPerPixel="1",
                 Color=f"{r:.3f} {gg:.3f} {b:.3f}", ColorMode="BaseColor",
                 ColorOpacity="1.000", ColorRange=f"{cmin:.3f} {cmax:.3f}", GammaCorrection="1.000")

            t = resize(thumb_mip.astype(np.float32), (256, 256), anti_aliasing=True, preserve_range=True)
            thumbs.append((np.clip((t - cmin) / (cmax - cmin), 0, 1), (r, gg, b)))

        # Imaris thumbnail: 256 x 256 RGBA, stored interleaved as (256, 1024) uint8
        rgb = np.zeros((256, 256, 3), np.float32)
        for img, col in thumbs:
            rgb += img[..., None] * np.array(col, np.float32)
        rgba = np.concatenate([np.clip(rgb, 0, 1) * 255, np.full((256, 256, 1), 255, np.float32)], 2)
        f.create_group("Thumbnail").create_dataset("Data", data=rgba.astype(np.uint8).reshape(256, 1024))
    return path

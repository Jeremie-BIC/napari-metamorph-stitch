"""Flat-field (uneven illumination) correction estimated from the tiles themselves.

Model: raw = dark + flat * signal, with ``flat`` a smooth illumination profile
(mean 1) shared by all tiles of a channel and ``dark`` the camera offset.

Without reference images, ``flat`` is estimated as the per-pixel median of many
tiles and planes (structures fall at different places in each image, so the
median mostly sees the background lit by the illumination), heavily smoothed.
Correction: ``(raw - dark) / flat + dark`` (keeps the camera offset, so
intensities stay comparable to the raw data).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np


from .metamorph_io import Acquisition, PlaneReader


@dataclass
class FlatField:
    flat: np.ndarray  # (Y, X) float32, mean 1
    dark: float

    def __post_init__(self):
        self._inv = (1.0 / self.flat).astype(np.float32)

    @property
    def corner_to_center(self) -> float:
        f = self.flat
        h, w = f.shape
        k = max(4, min(h, w) // 20)
        c = f[h // 2 - k : h // 2 + k, w // 2 - k : w // 2 + k].mean()
        corners = np.mean([f[:k, :k].mean(), f[:k, -k:].mean(), f[-k:, :k].mean(), f[-k:, -k:].mean()])
        return float(corners / c)

    @property
    def range(self) -> tuple[float, float]:
        return float(self.flat.min()), float(self.flat.max())

    def apply(self, plane: np.ndarray) -> np.ndarray:
        out = plane.astype(np.float32)
        out -= self.dark
        out *= self._inv
        out += self.dark
        if np.issubdtype(plane.dtype, np.integer):
            info = np.iinfo(plane.dtype)
            np.rint(out, out=out)
            np.clip(out, info.min, info.max, out=out)
            return out.astype(plane.dtype)
        return out


def _downsample(a: np.ndarray, f: int) -> np.ndarray:
    h, w = a.shape
    return a[: h // f * f, : w // f * f].reshape(h // f, f, w // f, f).mean((1, 3), dtype=np.float32)


def estimate_flatfield(
    acq: Acquisition,
    channel: int,
    reader: PlaneReader,
    z_stride: int = 4,
    bin_factor: int = 8,
    degree: int = 4,
    workers: int = 16,
) -> FlatField:
    tiles = acq.tiles[channel]
    jobs = [(tiles[s].path, z) for s in acq.stage_indices for z in range(0, acq.n_planes, max(1, z_stride))]

    def _one(job):
        return _downsample(reader.read(*job), bin_factor)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        small = np.stack(list(pool.map(_one, jobs)))

    dark = float(np.percentile(small, 0.1))
    sig = small - dark

    # Only use sample (tissue) pixels: empty background would be taken for "less
    # illuminated" wherever the tissue is often absent, and over-corrected.
    from skimage.filters import threshold_otsu

    thr = threshold_otsu(np.log1p(np.clip(sig, 0, None))[::4].ravel())
    mask = np.log1p(np.clip(sig, 0, None)) > thr
    data = np.where(mask, sig, np.nan)
    count = mask.sum(0)
    import warnings

    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN pixels (no tissue)
        med = np.nanmedian(data, axis=0)
    valid = (count >= max(3, 0.05 * len(small))) & np.isfinite(med) & (med > 0)
    if valid.mean() < 0.2:  # not enough tissue: fall back to all pixels
        med = np.median(sig, axis=0)
        valid = med > 0

    # Smooth, robust surface: weighted 2D polynomial fit on the valid pixels
    # (cannot create local artefacts, extrapolates gently where tissue is absent).
    h, w = med.shape
    yy, xx = np.mgrid[0:h, 0:w]
    yn, xn = (yy / (h - 1)) * 2 - 1, (xx / (w - 1)) * 2 - 1
    terms = [yn ** i * xn ** j for i in range(degree + 1) for j in range(degree + 1 - i)]
    A = np.stack([t[valid] for t in terms], 1)
    sw = np.sqrt(count[valid].astype(np.float64))
    coef, *_ = np.linalg.lstsq(A * sw[:, None], med[valid] * sw, rcond=None)

    H, W = acq.tile_shape
    Y, X = np.mgrid[0:H, 0:W].astype(np.float32)
    Yn, Xn = (Y / (H - 1)) * 2 - 1, (X / (W - 1)) * 2 - 1
    k = 0
    flat = np.zeros((H, W), np.float32)
    for i in range(degree + 1):
        for j in range(degree + 1 - i):
            flat += np.float32(coef[k]) * Yn ** i * Xn ** j
            k += 1
    flat /= flat.mean()
    flat = np.clip(flat, 0.2, None).astype(np.float32)
    return FlatField(flat, dark)


def estimate_all(acq: Acquisition, reader: PlaneReader, channels=None, **kw) -> dict[int, FlatField]:
    channels = channels or sorted(acq.tiles)
    return {w: estimate_flatfield(acq, w, reader, **kw) for w in channels}

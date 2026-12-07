"""Tile placement (stage positions + overlap registration) and fusion."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
from skimage.registration import phase_cross_correlation

from .metamorph_io import Acquisition, PlaneReader

ORIENTATIONS = list(itertools.product([1, -1], [1, -1], [False, True]))  # (sign_x, sign_y, swap)


@dataclass
class Placement:
    stage_indices: list[int]
    offsets: np.ndarray  # (n, 2) integer (y, x) top-left of each tile in the mosaic
    tile_shape: tuple[int, int]
    orientation: tuple[int, int, bool]
    links: list[dict] = field(default_factory=list)  # registration diagnostics

    @property
    def mosaic_shape(self) -> tuple[int, int]:
        ext = self.offsets.max(0) + np.array(self.tile_shape)
        return int(ext[0]), int(ext[1])


# --------------------------------------------------------------------------- #
# Stage positions -> pixels
# --------------------------------------------------------------------------- #
def stage_to_pixels(acq: Acquisition, orientation) -> np.ndarray:
    sx, sy, swap = orientation
    tiles = acq.tiles[1]
    px = acq.pixel_size
    pos = []
    for s in acq.stage_indices:
        t = tiles[s]
        x, y = sx * t.stage_x / px, sy * t.stage_y / px
        if swap:
            x, y = y, x
        pos.append((y, x))
    pos = np.array(pos, dtype=float)
    return pos - pos.min(0)


# --------------------------------------------------------------------------- #
# Overlap helpers
# --------------------------------------------------------------------------- #
def _overlap(a: np.ndarray, b: np.ndarray, dy: int, dx: int):
    """Overlapping regions when b's origin is at (dy, dx) in a's frame."""
    H, W = a.shape
    y0, y1 = max(0, dy), min(H, b.shape[0] + dy)
    x0, x1 = max(0, dx), min(W, b.shape[1] + dx)
    if y1 - y0 < 16 or x1 - x0 < 16:
        return None
    return a[y0:y1, x0:x1], b[y0 - dy : y1 - dy, x0 - dx : x1 - dx]


def _ncc(p: np.ndarray, q: np.ndarray) -> float:
    p = p - p.mean()
    q = q - q.mean()
    d = np.sqrt((p * p).sum() * (q * q).sum())
    return float((p * q).sum() / d) if d > 0 else 0.0


def register_pair(a, b, pred_dy, pred_dx, max_shift=60):
    """Refine the offset of b relative to a around a predicted offset.

    The search window is the predicted overlap enlarged by ``max_shift`` so
    that phase correlation can see the true overlap. Returns (dy, dx, ncc) or
    None when the tiles do not overlap.
    """
    H, W = a.shape
    m = max_shift
    # predicted overlap in a's frame, enlarged
    y0, y1 = max(0, pred_dy - m), min(H, pred_dy + b.shape[0] + m)
    x0, x1 = max(0, pred_dx - m), min(W, pred_dx + b.shape[1] + m)
    if y1 - y0 < 32 or x1 - x0 < 32:
        return None
    ra = a[y0:y1, x0:x1]
    # same window in b's frame
    by0, bx0 = y0 - pred_dy, x0 - pred_dx
    rb = np.zeros_like(ra)
    sy0, sx0 = max(0, by0), max(0, bx0)
    sy1, sx1 = min(b.shape[0], by0 + ra.shape[0]), min(b.shape[1], bx0 + ra.shape[1])
    if sy1 <= sy0 or sx1 <= sx0:
        return None
    rb[sy0 - by0 : sy1 - by0, sx0 - bx0 : sx1 - bx0] = b[sy0:sy1, sx0:sx1]
    # pad region where b is absent with its mean to limit edge effects
    mask = np.zeros(ra.shape, bool)
    mask[sy0 - by0 : sy1 - by0, sx0 - bx0 : sx1 - bx0] = True
    rb[~mask] = rb[mask].mean()

    candidates = [(0, 0)]
    try:
        shift, _, _ = phase_cross_correlation(ra, rb, normalization=None)
        candidates.append((int(round(shift[0])), int(round(shift[1]))))
    except Exception:
        pass
    # phase correlation is ambiguous modulo the window size -> also test wraps
    hh, ww = ra.shape
    extra = []
    for cy, cx in candidates[1:]:
        for ky in (-hh, 0, hh):
            for kx in (-ww, 0, ww):
                extra.append((cy + ky, cx + kx))
    candidates += extra

    best = None
    for ey, ex in candidates:
        if abs(ey) > m or abs(ex) > m:
            continue
        o = _overlap(a, b, pred_dy + ey, pred_dx + ex)
        if o is None:
            continue
        v = _ncc(o[0].astype(np.float32), o[1].astype(np.float32))
        if best is None or v > best[2]:
            best = (pred_dy + ey, pred_dx + ex, v)
    if best is None:
        return None
    # local hill-climb (+-2 px) to polish
    dy, dx, v = best
    improved = True
    while improved:
        improved = False
        for ey, ex in itertools.product((-2, -1, 0, 1, 2), repeat=2):
            if (ey, ex) == (0, 0) or abs(dy + ey - pred_dy) > m or abs(dx + ex - pred_dx) > m:
                continue
            o = _overlap(a, b, dy + ey, dx + ex)
            if o is None:
                continue
            vv = _ncc(o[0].astype(np.float32), o[1].astype(np.float32))
            if vv > v + 1e-6:
                dy, dx, v, improved = dy + ey, dx + ex, vv, True
    return dy, dx, v


def neighbour_pairs(pos: np.ndarray, tile_shape, min_overlap=20):
    H, W = tile_shape
    pairs = []
    for i, j in itertools.combinations(range(len(pos)), 2):
        d = pos[j] - pos[i]
        oy, ox = H - abs(d[0]), W - abs(d[1])
        if oy >= min_overlap and ox >= min_overlap:
            pairs.append((i, j))
    return pairs


# --------------------------------------------------------------------------- #
# Projections used for registration
# --------------------------------------------------------------------------- #
def tile_projections(
    acq: Acquisition,
    channel: int,
    reader: PlaneReader,
    z_stride: int = 1,
    progress: Callable[[int, int], None] | None = None,
) -> list[np.ndarray]:
    tiles = acq.tiles[channel]
    zs = range(0, acq.n_planes, max(1, z_stride))
    projs = []
    total = len(acq.stage_indices) * len(zs)
    k = 0
    for s in acq.stage_indices:
        mip = None
        for z in zs:
            p = reader.read(tiles[s].path, z)
            mip = p if mip is None else np.maximum(mip, p)
            k += 1
            if progress and k % 10 == 0:
                progress(k, total)
        projs.append(mip.astype(np.float32))
    return projs


def detect_orientation(acq: Acquisition, projs: list[np.ndarray], max_shift=60):
    """Try the 8 axis flips/swaps and keep the one giving the best overlaps."""
    scores = []
    for ori in ORIENTATIONS:
        pos = stage_to_pixels(acq, ori)
        pairs = neighbour_pairs(pos, acq.tile_shape)
        vals = []
        for i, j in pairs:
            d = np.round(pos[j] - pos[i]).astype(int)
            r = register_pair(projs[i], projs[j], int(d[0]), int(d[1]), max_shift)
            if r is not None:
                vals.append(r[2])
        scores.append((float(np.median(vals)) if vals else -1.0, ori))
    scores.sort(key=lambda t: -t[0])
    return scores[0][1], scores


# --------------------------------------------------------------------------- #
# Global optimisation
# --------------------------------------------------------------------------- #
def solve_positions(stage_pos, links, prior_weight=1e-3, max_residual=8.0):
    """Weighted least squares on pairwise offsets, anchored softly to the stage."""
    n = len(stage_pos)
    links = list(links)
    for _ in range(10):
        rows, rhs, w = [], [], []
        for L in links:
            r = np.zeros(n)
            r[L["j"]], r[L["i"]] = 1, -1
            rows.append(r)
            rhs.append(L["d"])
            w.append(max(L["ncc"], 1e-3))
        for k in range(n):
            r = np.zeros(n)
            r[k] = 1
            rows.append(r)
            rhs.append(stage_pos[k])
            w.append(prior_weight)
        A = np.array(rows) * np.sqrt(w)[:, None]
        B = np.array(rhs, dtype=float) * np.sqrt(w)[:, None]
        sol, *_ = np.linalg.lstsq(A, B, rcond=None)
        res = [np.abs(sol[L["j"]] - sol[L["i"]] - L["d"]).max() for L in links]
        if not links or max(res) <= max_residual:
            break
        worst = int(np.argmax(res))
        links[worst]["rejected"] = "residual"
        links.pop(worst)
    return sol, links


def compute_placement(
    acq: Acquisition,
    orientation=(-1, 1, False),
    register: bool = True,
    reg_channel: int = 1,
    z_stride: int = 2,
    max_shift: int = 60,
    min_ncc: float = 0.3,
    reader: PlaneReader | None = None,
    auto_orientation: bool = False,
    log: Callable[[str], None] = print,
    progress: Callable[[int, int], None] | None = None,
) -> Placement:
    reader = reader or PlaneReader()
    projs = None
    if register or auto_orientation:
        log("Calcul des projections (MIP) pour le recalage…")
        projs = tile_projections(acq, reg_channel, reader, z_stride, progress)
    if auto_orientation:
        orientation, scores = detect_orientation(acq, projs, max_shift)
        log("Orientation détectée (sign_x, sign_y, swap) = %s  [score %.3f]" % (orientation, scores[0][0]))

    pos = stage_to_pixels(acq, orientation)
    all_links = []
    if register:
        accepted = []
        for i, j in neighbour_pairs(pos, acq.tile_shape):
            d = np.round(pos[j] - pos[i]).astype(int)
            r = register_pair(projs[i], projs[j], int(d[0]), int(d[1]), max_shift)
            L = {"i": i, "j": j, "stage_d": d.tolist()}
            if r is None:
                L["rejected"] = "no overlap"
            else:
                L.update(d=np.array(r[:2], float), ncc=r[2])
                if r[2] < min_ncc:
                    L["rejected"] = f"ncc<{min_ncc}"
                else:
                    accepted.append(L)
            all_links.append(L)
        # Stage axes are usually slightly rotated/scaled w.r.t. the camera: learn
        # that linear map from the good links so that tiles which cannot be
        # registered (empty, no overlap signal) are still placed correctly.
        prior = pos
        if len(accepted) >= 2:
            S = np.array([L["stage_d"] for L in accepted], float)
            D = np.array([L["d"] for L in accepted], float)
            M, *_ = np.linalg.lstsq(S, D, rcond=None)
            if np.linalg.matrix_rank(S) == 2 and np.allclose(M, np.eye(2), atol=0.1):
                prior = pos @ M
                log(f"Correction platine→caméra : rotation {np.degrees(np.arctan2(M[0,1], M[0,0])):.2f}°, "
                    f"échelle {np.sqrt(abs(np.linalg.det(M))):.4f}")
        pos, kept = solve_positions(prior, accepted)
        s = acq.stage_indices
        for L in all_links:
            tag = "OK" if L in kept else f"rejeté ({L.get('rejected', '?')})"
            if "d" in L:
                corr = (L["d"] - np.array(L["stage_d"])).astype(int).tolist()
                log(f"  s{s[L['i']]} ↔ s{s[L['j']]}: ncc={L['ncc']:.2f} correction={corr} {tag}")
            else:
                log(f"  s{s[L['i']]} ↔ s{s[L['j']]}: {tag}")
    offsets = np.round(pos - pos.min(0)).astype(int)
    return Placement(acq.stage_indices, offsets, acq.tile_shape, orientation, all_links)


# --------------------------------------------------------------------------- #
# Fusion
# --------------------------------------------------------------------------- #
def blend_weights(shape, mode="linear") -> np.ndarray:
    H, W = shape
    if mode != "linear":
        return np.ones(shape, np.float32)
    wy = np.minimum(np.arange(H), np.arange(H)[::-1]).astype(np.float32) + 1
    wx = np.minimum(np.arange(W), np.arange(W)[::-1]).astype(np.float32) + 1
    return np.outer(wy, wx)


def fuse_planes(planes, placement: Placement, mode="linear", out_dtype=np.uint16):
    """Fuse one 2D plane per tile. mode: 'linear' | 'average' | 'max' | 'overwrite'."""
    Hm, Wm = placement.mosaic_shape
    H, W = placement.tile_shape
    if mode == "max":
        out = np.zeros((Hm, Wm), planes[0].dtype)
        for p, (oy, ox) in zip(planes, placement.offsets):
            v = out[oy : oy + H, ox : ox + W]
            np.maximum(v, p, out=v)
        return out.astype(out_dtype, copy=False)
    if mode == "overwrite":
        out = np.zeros((Hm, Wm), planes[0].dtype)
        for p, (oy, ox) in zip(planes, placement.offsets):
            out[oy : oy + H, ox : ox + W] = p
        return out.astype(out_dtype, copy=False)
    w = blend_weights((H, W), "linear" if mode == "linear" else "flat")
    acc = np.zeros((Hm, Wm), np.float32)
    wsum = np.zeros((Hm, Wm), np.float32)
    for p, (oy, ox) in zip(planes, placement.offsets):
        acc[oy : oy + H, ox : ox + W] += p.astype(np.float32) * w
        wsum[oy : oy + H, ox : ox + W] += w
    np.divide(acc, wsum, out=acc, where=wsum > 0)
    if np.issubdtype(np.dtype(out_dtype), np.integer):
        info = np.iinfo(out_dtype)
        np.clip(acc, info.min, info.max, out=acc)
        acc = np.rint(acc)
    return acc.astype(out_dtype)


def lazy_mosaic(acq: Acquisition, placement: Placement, reader: PlaneReader, mode="linear"):
    """Dask array (C, Z, Y, X) computed plane by plane on demand."""
    import dask
    import dask.array as da

    Hm, Wm = placement.mosaic_shape
    paths = {
        w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in acq.tiles
    }

    def _plane(w, z):
        planes = [reader.read(p, z) for p in paths[w]]
        return fuse_planes(planes, placement, mode, planes[0].dtype)

    chans = []
    for w in sorted(acq.tiles):
        zs = [
            da.from_delayed(dask.delayed(_plane)(w, z), (Hm, Wm), np.uint16)
            for z in range(acq.n_planes)
        ]
        chans.append(da.stack(zs))
    return da.stack(chans)


def fused_mip(acq, placement, reader, channel, mode="linear", progress=None):
    """2D stitched maximum projection of one channel (projection then fusion)."""
    tiles = acq.tiles[channel]
    planes = []
    n = len(placement.stage_indices)
    for k, s in enumerate(placement.stage_indices):
        mip = None
        for z in range(acq.n_planes):
            p = reader.read(tiles[s].path, z)
            mip = p if mip is None else np.maximum(mip, p)
        planes.append(mip)
        if progress:
            progress(k + 1, n)
    return fuse_planes(planes, placement, mode, planes[0].dtype)


def export_ome_tiff(path, acq, placement, reader, mode="linear", progress=None, channels=None):
    """Write the full (C, Z, Y, X) mosaic to a BigTIFF OME-TIFF, plane by plane."""
    import tifffile

    channels = channels or sorted(acq.tiles)
    Hm, Wm = placement.mosaic_shape
    nz = acq.n_planes
    paths = {w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in channels}
    total = len(channels) * nz

    def planes():
        k = 0
        for w in channels:
            for z in range(nz):
                yield fuse_planes([reader.read(p, z) for p in paths[w]], placement, mode, np.uint16)
                k += 1
                if progress:
                    progress(k, total)

    meta = {
        "axes": "CZYX",
        "PhysicalSizeX": acq.pixel_size,
        "PhysicalSizeXUnit": "µm",
        "PhysicalSizeY": acq.pixel_size,
        "PhysicalSizeYUnit": "µm",
        "PhysicalSizeZ": acq.z_step,
        "PhysicalSizeZUnit": "µm",
        "Channel": {"Name": [acq.wavelengths[w - 1] for w in channels]},
    }
    with tifffile.TiffWriter(path, bigtiff=True, ome=True) as tw:
        tw.write(
            planes(),
            shape=(len(channels), nz, Hm, Wm),
            dtype=np.uint16,
            metadata=meta,
            photometric="minisblack",
        )

"""Tile placement (stage positions + overlap registration) and fusion."""

from __future__ import annotations

import itertools
import uuid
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


def orientation_from_labels(acq: Acquisition):
    """Stage -> image orientation from MetaMorph Scan Slide labels.

    Scan Slide names positions ``Row<r>_Col<c>``; in the image, columns go
    left to right and rows top to bottom. The stage displacement between
    neighbouring rows/columns therefore gives the axis signs and whether stage
    X/Y are swapped, whatever the stage or camera orientation. Returns None if
    the labels are missing or inconsistent.
    """
    import re

    grid = {}
    for s in acq.stage_indices:
        t = acq.tiles[1][s]
        m = re.fullmatch(r"\s*Row\s*(\d+)\s*_\s*Col\s*(\d+)\s*", str(t.label), re.IGNORECASE)
        if not m:
            return None
        grid[(int(m.group(1)), int(m.group(2)))] = (t.stage_x, t.stage_y)
    col_steps = [np.subtract(grid[(r, c + 1)], grid[(r, c)]) for (r, c) in grid if (r, c + 1) in grid]
    row_steps = [np.subtract(grid[(r + 1, c)], grid[(r, c)]) for (r, c) in grid if (r + 1, c) in grid]
    if not col_steps and not row_steps:
        return None
    col = np.median(col_steps, 0) if col_steps else None  # stage move = +1 column (image +x)
    row = np.median(row_steps, 0) if row_steps else None  # stage move = +1 row (image +y)
    ref = col if col is not None else row
    swap = bool(abs(ref[1]) > abs(ref[0])) if col is not None else bool(abs(ref[0]) > abs(ref[1]))
    if not swap:  # image x <- stage X, image y <- stage Y
        sx = (1 if col[0] > 0 else -1) if col is not None else None
        sy = (1 if row[1] > 0 else -1) if row is not None else None
    else:  # image x <- stage Y, image y <- stage X
        sy = (1 if col[1] > 0 else -1) if col is not None else None  # sign applied to stage Y
        sx = (1 if row[0] > 0 else -1) if row is not None else None  # sign applied to stage X
    if sx is None or sy is None:  # single row or column: one axis undetermined
        return None
    if col is not None and row is not None:  # sanity: the two steps must be roughly orthogonal
        cosang = abs(np.dot(col, row)) / (np.linalg.norm(col) * np.linalg.norm(row) + 1e-9)
        if cosang > 0.3:
            return None
    return (sx, sy, swap)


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
    from_labels = orientation_from_labels(acq) if auto_orientation else None
    if from_labels is not None:
        orientation = from_labels
        log("Orientation from MetaMorph Row/Col labels (sign_x, sign_y, swap) = %s" % (orientation,))
    if register or (auto_orientation and from_labels is None):
        log("Computing max projections for registration…")
        projs = tile_projections(acq, reg_channel, reader, z_stride, progress)
    if auto_orientation and from_labels is None:
        orientation, scores = detect_orientation(acq, projs, max_shift)
        log("Orientation detected from the images (sign_x, sign_y, swap) = %s  [score %.3f]"
            % (orientation, scores[0][0]))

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
                log(f"Stage→camera correction: rotation {np.degrees(np.arctan2(M[0,1], M[0,0])):.2f}°, "
                    f"scale {np.sqrt(abs(np.linalg.det(M))):.4f}")
        pos, kept = solve_positions(prior, accepted)
        s = acq.stage_indices
        for L in all_links:
            tag = "OK" if L in kept else f"rejected ({L.get('rejected', '?')})"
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
FUSION_MODES = ("linear", "average", "max", "overwrite")


def blend_weights(shape, mode="linear") -> np.ndarray:
    H, W = shape
    if mode != "linear":
        return np.ones(shape, np.float32)
    wy = np.minimum(np.arange(H), np.arange(H)[::-1]).astype(np.float32) + 1
    wx = np.minimum(np.arange(W), np.arange(W)[::-1]).astype(np.float32) + 1
    return np.outer(wy, wx)


class Fuser:
    """Fast plane fusion for a fixed placement.

    The mosaic is cut into rectangles along all tile edges. Each rectangle is
    covered by a fixed set of tiles: rectangles covered by a single tile are
    plain copies, only the overlap strips are blended (with weights normalised
    once, here). This is ~10x faster than blending whole tiles.
    """

    def __init__(self, placement: Placement, mode: str = "linear"):
        if mode not in FUSION_MODES:
            raise ValueError(f"mode must be one of {FUSION_MODES}")
        self.mode = mode
        self.shape = placement.mosaic_shape
        H, W = placement.tile_shape
        offs = [(int(oy), int(ox)) for oy, ox in placement.offsets]
        ys = sorted({v for oy, _ in offs for v in (oy, oy + H)})
        xs = sorted({v for _, ox in offs for v in (ox, ox + W)})
        w = blend_weights((H, W), "linear" if mode == "linear" else "flat")
        self.copies = []  # (mosaic slice, tile index, tile slice)
        self.blends = []  # (mosaic slice, [(tile index, tile slice, weight)])
        for y0, y1 in zip(ys[:-1], ys[1:]):
            for x0, x1 in zip(xs[:-1], xs[1:]):
                cover = [
                    i for i, (oy, ox) in enumerate(offs)
                    if oy <= y0 and y1 <= oy + H and ox <= x0 and x1 <= ox + W
                ]
                if not cover:
                    continue
                msl = (slice(y0, y1), slice(x0, x1))
                tsl = {
                    i: (slice(y0 - offs[i][0], y1 - offs[i][0]), slice(x0 - offs[i][1], x1 - offs[i][1]))
                    for i in cover
                }
                if len(cover) == 1 or mode == "overwrite":
                    i = cover[-1]  # overwrite: last tile wins
                    self.copies.append((msl, i, tsl[i]))
                elif mode == "max":
                    self.blends.append((msl, [(i, tsl[i], None) for i in cover]))
                else:
                    ws = [w[tsl[i]] for i in cover]
                    total = np.sum(ws, axis=0)
                    self.blends.append(
                        (msl, [(i, tsl[i], (wi / total).astype(np.float32)) for i, wi in zip(cover, ws)])
                    )

    def __call__(self, planes, out_dtype=None, out=None) -> np.ndarray:
        out_dtype = np.dtype(out_dtype or planes[0].dtype)
        if out is None:
            out = np.zeros(self.shape, out_dtype)
        for msl, i, tsl in self.copies:
            out[msl] = planes[i][tsl]
        integer = np.issubdtype(out_dtype, np.integer)
        for msl, parts in self.blends:
            if self.mode == "max":
                acc = planes[parts[0][0]][parts[0][1]].copy()
                for i, tsl, _ in parts[1:]:
                    np.maximum(acc, planes[i][tsl], out=acc)
                out[msl] = acc
                continue
            acc = None
            for i, tsl, wn in parts:
                v = planes[i][tsl] * wn
                acc = v if acc is None else np.add(acc, v, out=acc)
            if integer:
                info = np.iinfo(out_dtype)
                np.rint(acc, out=acc)
                np.clip(acc, info.min, info.max, out=acc)
            out[msl] = acc
        return out


def fuse_planes(planes, placement: Placement, mode="linear", out_dtype=np.uint16):
    """Fuse one 2D plane per tile. mode: 'linear' | 'average' | 'max' | 'overwrite'."""
    return Fuser(placement, mode)(planes, out_dtype)


class PlaneCache:
    """LRU cache of fused planes, with background prefetching of neighbours."""

    def __init__(self, compute, max_items=64, prefetch=4, workers=4):
        from collections import OrderedDict
        from concurrent.futures import ThreadPoolExecutor
        import threading

        self.compute = compute
        self.max_items = max_items
        self.prefetch = prefetch
        self._data = OrderedDict()
        self._pending = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers)

    def _get_future(self, key):
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return None, self._data[key]
            fut = self._pending.get(key)
            if fut is None:
                fut = self._pool.submit(self._compute_store, key)
                self._pending[key] = fut
            return fut, None

    def _compute_store(self, key):
        arr = self.compute(*key)
        with self._lock:
            self._data[key] = arr
            self._data.move_to_end(key)
            while len(self._data) > self.max_items:
                self._data.popitem(last=False)
            self._pending.pop(key, None)
        return arr

    def get(self, w, z, nz):
        fut, arr = self._get_future((w, z))
        if arr is None:
            arr = fut.result()
        for d in range(1, self.prefetch + 1):
            for zz in (z + d, z - d):
                if 0 <= zz < nz:
                    self._get_future((w, zz))
        return arr


def _read_tiles(reader, paths, z, ff=None):
    """Read one plane of each tile, flat-field corrected if ``ff`` is given."""
    if ff is None:
        return [reader.read(p, z) for p in paths]
    return [ff.apply(reader.read(p, z)) for p in paths]


def lazy_mosaic(acq: Acquisition, placement: Placement, reader: PlaneReader, mode="linear",
                cache_planes=None, prefetch=4, flat=None):
    """Dask array (C, Z, Y, X) computed plane by plane on demand (cached + prefetched)."""
    import dask
    import dask.array as da

    Hm, Wm = placement.mosaic_shape
    fuser = Fuser(placement, mode)
    paths = {w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in acq.tiles}
    nz = acq.n_planes
    if cache_planes is None:
        cache_planes = 16 * len(acq.tiles) + 2 * prefetch * len(acq.tiles)

    def _compute(w, z):
        return fuser(_read_tiles(reader, paths[w], z, (flat or {}).get(w)), np.uint16)

    cache = PlaneCache(_compute, max_items=cache_planes, prefetch=prefetch)
    token = f"metamorph-mosaic-{uuid.uuid4().hex}"

    def _plane(w, z):
        return cache.get(w, z, nz)

    dplane = dask.delayed(_plane, pure=False)

    chans = []
    for w in sorted(acq.tiles):
        zs = [
            da.from_delayed(dplane(w, z, dask_key_name=f"{token}-w{w}-z{z}"), (Hm, Wm), np.uint16)
            for z in range(nz)
        ]
        chans.append(da.stack(zs))
    return da.stack(chans)


def load_mosaic(acq: Acquisition, placement: Placement, reader: PlaneReader, mode="linear",
                channels=None, workers=None, progress=None, flat=None) -> np.ndarray:
    """Compute the whole (C, Z, Y, X) mosaic into RAM, in parallel."""
    import os
    from concurrent.futures import ThreadPoolExecutor

    channels = channels or sorted(acq.tiles)
    Hm, Wm = placement.mosaic_shape
    nz = acq.n_planes
    fuser = Fuser(placement, mode)
    paths = {w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in channels}
    out = np.zeros((len(channels), nz, Hm, Wm), np.uint16)
    jobs = [(ci, w, z) for ci, w in enumerate(channels) for z in range(nz)]

    def _one(job):
        ci, w, z = job
        fuser(_read_tiles(reader, paths[w], z, (flat or {}).get(w)), np.uint16, out=out[ci, z])

    workers = workers or min(32, (os.cpu_count() or 4))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for k, _ in enumerate(pool.map(_one, jobs), 1):
            if progress and (k % 8 == 0 or k == len(jobs)):
                progress(k, len(jobs))
    return out


def fused_mip(acq, placement, reader, channel, mode="linear", progress=None, flat=None):
    """2D stitched maximum projection of one channel (projection then fusion)."""
    tiles = acq.tiles[channel]
    planes = []
    n = len(placement.stage_indices)
    for k, s in enumerate(placement.stage_indices):
        mip = None
        for z in range(acq.n_planes):
            p = reader.read(tiles[s].path, z)
            mip = p.copy() if mip is None else np.maximum(mip, p, out=mip)
        ff = (flat or {}).get(channel)
        # the max commutes with the (positive, per-pixel) flat-field correction
        planes.append(ff.apply(mip) if ff is not None else mip)
        if progress:
            progress(k + 1, n)
    return fuse_planes(planes, placement, mode, planes[0].dtype)


def export_ome_tiff(path, acq, placement, reader, mode="linear", progress=None, channels=None,
                    flat=None):
    """Write the full (C, Z, Y, X) mosaic to a BigTIFF OME-TIFF, plane by plane."""
    import tifffile

    channels = channels or sorted(acq.tiles)
    Hm, Wm = placement.mosaic_shape
    nz = acq.n_planes
    paths = {w: [acq.tiles[w][s].path for s in placement.stage_indices] for w in channels}
    total = len(channels) * nz

    fuser = Fuser(placement, mode)

    def planes():
        k = 0
        for w in channels:
            for z in range(nz):
                yield fuser(_read_tiles(reader, paths[w], z, (flat or {}).get(w)), np.uint16)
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

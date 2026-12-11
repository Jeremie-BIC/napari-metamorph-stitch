"""Reading MetaMorph multi-position acquisitions (.nd / .scan + MetaSeries TIFFs)."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import tifffile


@dataclass
class Tile:
    path: Path
    stage_index: int  # 1-based "s" index
    label: str
    stage_x: float  # µm
    stage_y: float  # µm
    pixel_size: float  # µm / pixel
    shape: tuple[int, int]  # (Y, X)
    n_planes: int


@dataclass
class Acquisition:
    nd_path: Path
    info: dict
    wavelengths: list[str]  # names, index 0 -> w1
    tiles: dict[int, dict[int, Tile]]  # wave_index (1-based) -> stage_index -> Tile
    excluded: list[str] = field(default_factory=list)
    z_step: float = 1.0
    timepoint: int = 1

    @property
    def stage_indices(self) -> list[int]:
        first = next(iter(self.tiles.values()))
        return sorted(first)

    @property
    def pixel_size(self) -> float:
        first = next(iter(self.tiles.values()))
        return next(iter(first.values())).pixel_size

    @property
    def n_planes(self) -> int:
        first = next(iter(self.tiles.values()))
        return min(t.n_planes for t in first.values())

    @property
    def tile_shape(self) -> tuple[int, int]:
        first = next(iter(self.tiles.values()))
        return next(iter(first.values())).shape


def parse_nd(path: str | Path) -> dict:
    """Parse a MetaMorph .nd / .scan file (``"Key", value`` lines)."""
    info: dict = {}
    for line in Path(path).read_text(errors="replace").splitlines():
        m = re.match(r'\s*"([^"]+)"\s*,\s*(.*)$', line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val.startswith('"') and val.endswith('"'):
            val = val[1:-1]
        elif val.upper() in ("TRUE", "FALSE"):
            val = val.upper() == "TRUE"
        else:
            try:
                val = int(val)
            except ValueError:
                try:
                    val = float(val)
                except ValueError:
                    pass
        info[key] = val
    return info


_PROP = r'id="{}"\s+type="[^"]*"\s+value="([^"]*)"'


def _prop(desc: str, name: str, default=None):
    m = re.search(_PROP.format(re.escape(name)), desc)
    return m.group(1) if m else default


def read_tile_header(path: Path, stage_index: int) -> Tile:
    with tifffile.TiffFile(path) as tf:
        page = tf.pages[0]
        desc = page.description or ""
        n = len(tf.pages)
        shape = page.shape[-2:]
    x = _prop(desc, "stage-position-x")
    y = _prop(desc, "stage-position-y")
    if x is None or y is None:
        raise ValueError(f"No stage position in {path.name}")
    return Tile(
        path=path,
        stage_index=stage_index,
        label=_prop(desc, "stage-label", f"s{stage_index}"),
        stage_x=float(x),
        stage_y=float(y),
        pixel_size=float(_prop(desc, "spatial-calibration-x", 1.0)),
        shape=tuple(shape),
        n_planes=n,
    )


def read_z_step(path: Path) -> float:
    with tifffile.TiffFile(path) as tf:
        if len(tf.pages) < 2:
            return 1.0
        z0 = _prop(tf.pages[0].description or "", "z-position")
        z1 = _prop(tf.pages[1].description or "", "z-position")
    if z0 is None or z1 is None:
        return 1.0
    dz = abs(float(z1) - float(z0))
    return round(dz, 4) if dz > 0 else 1.0


def _find_file(folder: Path, stem: str, w: int | None, s: int, t: int, n_t: int):
    wpart = f"_w{w}*" if w is not None else ""
    tparts = [f"_t{t}"] + ([""] if n_t <= 1 else [])
    for tp in tparts:
        for ext in ("TIF", "tif", "STK", "stk", "TIFF", "tiff"):
            hits = sorted(folder.glob(f"{glob_escape(stem)}{wpart}_s{s}{tp}.{ext}"))
            if hits:
                return hits[0]
    return None


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


def load_acquisition(nd_path: str | Path, timepoint: int = 1) -> Acquisition:
    nd_path = Path(nd_path)
    info = parse_nd(nd_path)
    folder, stem = nd_path.parent, nd_path.stem
    n_w = int(info.get("NWavelengths", 1)) if info.get("DoWave", False) else 1
    n_s = int(info.get("NStagePositions", 1)) if info.get("DoStage", False) else 1
    n_t = int(info.get("NTimePoints", 1)) if info.get("DoTimelapse", False) else 1
    waves = [str(info.get(f"WaveName{i}", f"w{i}")) for i in range(1, n_w + 1)]

    files = {}
    for w in range(1, n_w + 1):
        for s in range(1, n_s + 1):
            f = _find_file(folder, stem, w if info.get("DoWave", False) else None, s, timepoint, n_t)
            if f is not None:
                files[w, s] = f
    empty = sorted(f.name for f in files.values() if f.stat().st_size == 0)
    if empty:
        raise ValueError(
            f"{len(empty)} image file(s) are empty (0 bytes), probably an incomplete copy "
            "- copy them again from the original data:\n  " + "\n  ".join(empty))

    tiles: dict[int, dict[int, Tile]] = {w: {} for w in range(1, n_w + 1)}
    for (w, s), f in files.items():
        tiles[w][s] = read_tile_header(f, s)

    # Keep only the positions that share the dominant pixel size / tile shape
    # (drops e.g. the "Overview" image of a Scan Slide acquisition).
    first = tiles[1]
    if not first:
        raise FileNotFoundError(f"No image file found next to {nd_path.name}")
    keys = [(round(t.pixel_size, 4), t.shape) for t in first.values()]
    dominant = max(set(keys), key=keys.count)
    excluded = []
    for s, t in list(first.items()):
        nd_label = str(info.get(f"Stage{s}", t.label))
        if (round(t.pixel_size, 4), t.shape) != dominant or nd_label.lower() == "overview":
            excluded.append(f"s{s} ({nd_label})")
            for w in tiles:
                tiles[w].pop(s, None)
    common = set.intersection(*(set(d) for d in tiles.values()))
    for w in tiles:
        tiles[w] = {s: tiles[w][s] for s in sorted(common)}

    z_step = read_z_step(next(iter(tiles[1].values())).path)
    return Acquisition(nd_path, info, waves, tiles, excluded, z_step, timepoint)


class _MappedFile:
    """Uncompressed, contiguous TIFF pages exposed as zero-copy numpy views."""

    def __init__(self, path: Path):
        with tifffile.TiffFile(path) as tf:
            pages = list(tf.pages)
            if not all(p.is_contiguous for p in pages):
                raise ValueError("not contiguous")
            self.offsets = [p.dataoffsets[0] for p in pages]
            self.shape = pages[0].shape
            self.dtype = pages[0].dtype.newbyteorder(tf.byteorder)
        self.mm = np.memmap(path, dtype=np.uint8, mode="r")

    def plane(self, z: int) -> np.ndarray:
        n = int(np.prod(self.shape))
        return np.frombuffer(self.mm, self.dtype, n, self.offsets[z]).reshape(self.shape)


class PlaneReader:
    """Thread-safe access to single planes of many TIFF files.

    Uncompressed MetaMorph TIFFs are memory-mapped (zero copy, no lock, fully
    parallel). Other files fall back to tifffile with a per-file lock.
    """

    def __init__(self):
        self._mapped: dict[Path, _MappedFile] = {}
        self._files: dict[Path, tifffile.TiffFile] = {}
        self._locks: dict[Path, threading.Lock] = {}
        self._glock = threading.Lock()

    def read(self, path: Path, z: int) -> np.ndarray:
        m = self._mapped.get(path)
        if m is not None:
            return m.plane(z)
        with self._glock:
            if path not in self._mapped and path not in self._files:
                try:
                    self._mapped[path] = _MappedFile(path)
                except Exception:  # noqa: BLE001 - compressed / odd layout
                    self._files[path] = tifffile.TiffFile(path)
                    self._locks[path] = threading.Lock()
            m = self._mapped.get(path)
            if m is None:
                tf, lock = self._files[path], self._locks[path]
        if m is not None:
            return m.plane(z)
        with lock:
            return tf.pages[z].asarray()

    def close(self):
        with self._glock:
            for tf in self._files.values():
                tf.close()
            self._files.clear()
            self._locks.clear()
            self._mapped.clear()


def wavelength_colormap(name: str) -> str:
    m = re.search(r"(\d{3})", name)
    if not m:
        return "gray"
    nm = int(m.group(1))
    if nm < 430:
        return "blue"
    if nm < 520:
        return "green"
    if nm < 600:
        return "red" if nm >= 560 else "yellow"
    return "magenta"

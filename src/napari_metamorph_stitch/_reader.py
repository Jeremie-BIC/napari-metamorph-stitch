"""Open a MetaMorph .nd/.scan file directly in napari (stage positions + recalage)."""

from pathlib import Path

from .metamorph_io import PlaneReader, load_acquisition, wavelength_colormap
from .stitching import compute_placement, lazy_mosaic


def get_reader(path):
    if isinstance(path, list):
        path = path[0]
    if Path(path).suffix.lower() in (".nd", ".scan"):
        return read_nd
    return None


def read_nd(path):
    if isinstance(path, list):
        path = path[0]
    acq = load_acquisition(path)
    reader = PlaneReader()
    pl = compute_placement(acq, orientation=(-1, 1, False), register=True, reader=reader)
    data = lazy_mosaic(acq, pl, reader, "linear")
    px, dz = acq.pixel_size, acq.z_step
    layers = []
    for ci, w in enumerate(sorted(acq.tiles)):
        name = acq.wavelengths[w - 1]
        layers.append((data[ci], {
            "name": f"{Path(path).stem} {name}",
            "scale": (dz, px, px),
            "colormap": wavelength_colormap(name),
            "blending": "additive",
        }, "image"))
    return layers

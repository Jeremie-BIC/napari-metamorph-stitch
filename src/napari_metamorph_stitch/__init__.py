"""Stitch MetaMorph multi-position (Scan Slide) acquisitions in napari."""

__version__ = "0.1.0"

from .metamorph_io import load_acquisition  # noqa: F401
from .stitching import compute_placement, export_ome_tiff, lazy_mosaic  # noqa: F401

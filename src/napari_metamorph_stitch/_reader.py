"""Drag & drop of a MetaMorph .nd/.scan file onto napari.

The file is handed to the MetaMorph Stitcher panel (opened if needed), so drag
& drop behaves exactly like choosing the file in the panel and clicking Stitch:
same settings, progress, log, and layers.
"""

from pathlib import Path


def get_reader(path):
    if isinstance(path, list):
        if len(path) != 1:
            return None
        path = path[0]
    if Path(path).suffix.lower() in (".nd", ".scan"):
        return read_nd
    return None


def read_nd(path):
    if isinstance(path, list):
        path = path[0]
    import napari

    viewer = napari.current_viewer()
    if viewer is None:
        raise RuntimeError("MetaMorph Stitcher: no napari viewer to open the file in")
    _, widget = viewer.window.add_plugin_dock_widget("napari-metamorph-stitch", "MetaMorph Stitcher")
    widget.open_file(path)  # loads and stitches
    # layers are added by the panel when stitching is finished
    return [(None,)]

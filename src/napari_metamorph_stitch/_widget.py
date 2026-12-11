"""napari dock widget for stitching MetaMorph multi-position acquisitions."""

from __future__ import annotations

import queue
import threading
import traceback
from pathlib import Path

import numpy as np
from magicgui.widgets import (
    CheckBox,
    ComboBox,
    Container,
    FileEdit,
    Label,
    ProgressBar,
    PushButton,
    SpinBox,
    TextEdit,
)
from napari.qt.threading import thread_worker
from napari.utils.notifications import show_error, show_info

from .flatfield import estimate_all
from .metamorph_io import PlaneReader, load_acquisition, wavelength_colormap
from .stitching import (
    FUSION_MODES,
    compute_placement,
    export_ome_tiff,
    fused_mip,
    lazy_mosaic,
    load_mosaic,
)

ORIENT_CHOICES = {
    "Auto (MetaMorph labels, else images)": None,
    "X flipped": (-1, 1, False),
    "No flip": (1, 1, False),
    "Y flipped": (1, -1, False),
    "X and Y flipped": (-1, -1, False),
}
DEFAULT_REG_WAVELENGTH = "488"
OUT_RAM = "3D stack in RAM (fast scrolling)"
OUT_LAZY = "3D stack, lazy (low memory)"
OUT_MIP = "2D max projection"


def _available_ram() -> int:
    try:
        import psutil

        return int(psutil.virtual_memory().available)
    except Exception:  # noqa: BLE001
        return 0


class StitchError(Exception):
    """Error raised in the worker thread.

    Deliberately not a RuntimeError: superqt's generator workers swallow
    RuntimeErrors (taken for a deleted worker) without emitting any signal,
    which left the panel spinning forever.
    """


def run_in_thread(fn, on_progress, on_done, on_error):
    """Run ``fn(report)`` in a worker thread; ``report(text, k, n)`` updates the UI."""

    @thread_worker
    def gen():
        q: queue.Queue = queue.Queue()
        box = {}

        def report(text, k=0, n=0):
            q.put((text, k, n))

        def target():
            try:
                box["result"] = fn(report)
            except BaseException as e:  # noqa: BLE001
                box["error"] = e
                box["tb"] = traceback.format_exc()
            q.put(None)

        threading.Thread(target=target, daemon=True).start()
        while (item := q.get()) is not None:
            yield item
        if "error" in box:
            raise StitchError(box["tb"])
        return box.get("result")

    w = gen()
    w.yielded.connect(lambda item: on_progress(*item))
    w.returned.connect(on_done)
    w.errored.connect(on_error)
    w.start()
    return w


class StitchWidget(Container):
    def __init__(self, napari_viewer):
        super().__init__(labels=True)
        self.viewer = napari_viewer
        self.reader = PlaneReader()
        self.acq = None
        self.placement = None
        self.flat = None  # {channel: FlatField} used for the current mosaic
        self._busy = False
        self._queued = None  # file selected while a job was running
        self._layers = []  # mosaic layers added by this panel (replaced on the next file)

        self.file = FileEdit(label="MetaMorph file", filter="*.nd *.scan *.ND *.SCAN", mode="r")
        self.info = Label(label="Acquisition", value="-")
        self.stage_orient = ComboBox(
            label="Stage orientation", choices=list(ORIENT_CHOICES),
            value="Auto (MetaMorph labels, else images)",
        )
        self.register = CheckBox(label="Refine with overlap registration", value=True)
        self.reg_channel = ComboBox(label="Registration channel", choices=[])
        self.z_stride = SpinBox(label="Z step for registration MIP", value=2, min=1, max=50)
        self.max_shift = SpinBox(label="Max correction (px)", value=60, min=0, max=500)
        self.blend = ComboBox(label="Blending", choices=list(FUSION_MODES), value="linear")
        self.flatfield = CheckBox(label="Correct uneven illumination (flat-field)", value=True)
        self.output = ComboBox(label="Output", choices=[OUT_RAM, OUT_LAZY, OUT_MIP], value=OUT_RAM)
        self.run_btn = PushButton(text="Stitch")
        self.export_btn = PushButton(text="Export (Imaris .ims / OME-TIFF)...", enabled=False)
        self.status = Label(label="Status", value="Choose a .nd / .scan file")
        self.progress = ProgressBar(label="Progress", value=0, min=0, max=100)
        self.log = TextEdit(label="Log", value="")
        self.log.native.setReadOnly(True)
        self.log.min_height = 160

        self.extend([
            self.file, self.info, self.run_btn,
            self.export_btn, self.status, self.progress, self.log,
        ])
        # Expert settings: defaults are fine for MetaMorph Scan Slide data,
        # so they live in a collapsed "Advanced settings" section.
        from superqt import QCollapsible

        self.advanced = Container(
            widgets=[self.stage_orient, self.register, self.reg_channel,
                     self.z_stride, self.max_shift, self.flatfield, self.blend, self.output],
            labels=True,
        )
        self.advanced.margins = (0, 0, 0, 0)
        self._adv_box = QCollapsible("Advanced settings")
        self._adv_box.addWidget(self.advanced.native)
        self._adv_box.collapse(animate=False)
        layout = self.native.layout()
        layout.insertWidget(layout.indexOf(self.info.native.parentWidget()) + 1, self._adv_box)
        self.file.changed.connect(self._on_file)
        self.run_btn.clicked.connect(self.run)
        self.export_btn.clicked.connect(self._export)

    # ------------------------------------------------------------------ utils
    def _print(self, msg: str):
        self.log.value = (self.log.value + "\n" + msg).strip()
        sb = self.log.native.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_progress(self, text, k=0, n=0):
        if text:
            self.status.value = text
        if n > 0:
            self.progress.max = n
            self.progress.value = k
        else:
            self.progress.max = 0  # busy indicator while no count is known

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.run_btn.enabled = not busy
        self.export_btn.enabled = (not busy) and self.placement is not None
        if not busy:
            self.progress.max = 100
            self.progress.value = 0
            if self._queued is not None:  # a file chosen while busy: open it now
                from qtpy.QtCore import QTimer

                queued, self._queued = self._queued, None
                QTimer.singleShot(0, lambda: self._on_file(queued))

    def _fail(self, err):
        # always unlock the panel first, whatever happens next
        self._set_busy(False)
        msg = str(err)
        last = msg.strip().splitlines()[-1] if msg.strip() else repr(err)
        self.status.value = "Error: " + last
        self._print("ERROR:\n" + msg)
        try:
            show_error(f"MetaMorph Stitcher: {last}")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ file
    def open_file(self, path):
        """Load a file and stitch it (used by drag & drop)."""
        path = Path(path)
        if Path(self.file.value) == path:  # same file again: no "changed" event
            self._on_file(path)
        else:
            self.file.value = path  # triggers _on_file

    def _on_file(self, path):
        """A file was selected: load it, then stitch it right away."""
        path = Path(path)
        if not path.is_file():
            return
        if self._busy:  # never swap the acquisition under a running job
            self._queued = path
            self.status.value = f"Will open {path.name} when the current job is done"
            return
        self._clear_layers()  # lazy layers read through self.reader, which is closed below
        try:
            self.reader.close()
            self.acq = load_acquisition(path)
        except Exception as e:  # noqa: BLE001
            self.acq = None
            self._fail(f"Cannot read {path.name}: {e}")
            return
        a = self.acq
        self.placement = None
        self.export_btn.enabled = False
        choices = [f"w{i} - {n}" for i, n in enumerate(a.wavelengths, 1)]
        self.reg_channel.choices = choices
        # default registration channel: 488 nm if present, else the first one
        self.reg_channel.value = next((c for c in choices if DEFAULT_REG_WAVELENGTH in c), choices[0])
        self.info.value = (
            f"{len(a.stage_indices)} tiles {a.tile_shape[1]}x{a.tile_shape[0]} px, "
            f"{len(a.wavelengths)} channels, {a.n_planes} Z planes ({a.z_step:g} um), "
            f"{a.pixel_size:g} um/px"
        )
        self._print(f"Loaded: {path}")
        for s in a.stage_indices:
            t = a.tiles[1][s]
            self._print(f"  s{s} {t.label}: X={t.stage_x:.1f} Y={t.stage_y:.1f} um")
        if a.excluded:
            self._print("Skipped (different calibration / overview): " + ", ".join(a.excluded))
        # RAM mode only if the stack fits comfortably
        H, W = a.tile_shape
        est = len(a.wavelengths) * a.n_planes * H * W * 2 * len(a.stage_indices) * 0.9
        avail = _available_ram()
        if avail and est > 0.5 * avail and self.output.value == OUT_RAM:
            self.output.value = OUT_LAZY
            self._print(f"Stack ~{est / 1e9:.1f} GB > half of free RAM: switching to lazy mode.")
        self.status.value = f"Ready ({est / 1e9:.1f} GB once stitched)"
        self.run()  # stitch automatically; change settings and click Stitch to redo

    # ------------------------------------------------------------------ run
    def run(self):
        if self._busy:
            return
        if self.acq is None:
            self.status.value = "Choose a .nd or .scan file first"
            return
        acq, reader = self.acq, self.reader
        ori = ORIENT_CHOICES[self.stage_orient.value]
        reg_ch = (self.reg_channel.choices.index(self.reg_channel.value) + 1) if self.reg_channel.value else 1
        opts = dict(
            orientation=ori or (-1, 1, False),
            auto_orientation=ori is None,
            register=self.register.value,
            reg_channel=reg_ch,
            z_stride=self.z_stride.value,
            max_shift=self.max_shift.value,
        )
        mode, output = self.blend.value, self.output.value
        do_flat = self.flatfield.value
        n_tiles = len(acq.stage_indices)

        def job(report):
            msgs = []

            def log(m):
                msgs.append(m)
                report(m if not m.startswith("  ") else "")

            report("Computing tile placement...")
            pl = compute_placement(
                acq, reader=reader, log=log,
                progress=lambda k, n: report("Max projections for registration...", k, n),
                **opts,
            )
            flat = None
            if do_flat:
                report("Estimating illumination (flat-field)...")
                flat = estimate_all(acq, reader)
                for w, f in flat.items():
                    log(f"Flat-field {acq.wavelengths[w - 1]}: corners at {100 * f.corner_to_center:.0f}% "
                        f"of centre, correction x{1 / f.range[1]:.2f} to x{1 / f.range[0]:.2f}")
            data = None
            if output == OUT_RAM:
                data = load_mosaic(
                    acq, pl, reader, mode, flat=flat,
                    progress=lambda k, n: report(f"Fusing planes into RAM ({k}/{n})...", k, n),
                )
            elif output == OUT_MIP:
                data = []
                for i, w in enumerate(sorted(acq.tiles)):
                    data.append(fused_mip(
                        acq, pl, reader, w, mode, flat=flat,
                        progress=lambda k, n, i=i: report(
                            f"Max projection, channel {i + 1}/{len(acq.tiles)}...", k, n_tiles),
                    ))
            return pl, flat, msgs, data, output

        self._set_busy(True)
        self.log.value = self.log.value + "\n---"
        run_in_thread(job, self._on_progress, self._done, self._fail)

    def _done(self, ret):
        try:
            pl, flat, msgs, data, output = ret
            for m in msgs:
                self._print(m)
            self.placement = pl
            self.flat = flat
            Hm, Wm = pl.mosaic_shape
            self._print(f"Mosaic: {Wm}x{Hm} px, orientation {pl.orientation}")
            self._add_layers(pl, data, output)
            self.status.value = f"Done: {Wm}x{Hm} px mosaic"
            show_info("MetaMorph Stitcher: done")
        except Exception:  # noqa: BLE001
            self._fail(traceback.format_exc())
            return
        self._set_busy(False)

    def _add_layers(self, pl, data, output):
        acq = self.acq
        px, dz = acq.pixel_size, acq.z_step
        name0 = acq.nd_path.stem
        self._clear_layers()  # re-stitching replaces the previous mosaic
        if output == OUT_LAZY:
            data = lazy_mosaic(acq, pl, self.reader, self.blend.value, flat=self.flat)
        for ci, w in enumerate(sorted(acq.tiles)):
            wname = acq.wavelengths[w - 1]
            common = dict(colormap=wavelength_colormap(wname), blending="additive")
            if output == OUT_MIP:
                img = data[ci]
                self._layers.append(self.viewer.add_image(
                    img, name=f"{name0} MIP {wname}", scale=(px, px),
                    contrast_limits=self._limits(img), **common))
            else:
                stack = data[ci]
                mid = np.asarray(stack[acq.n_planes // 2])
                self._layers.append(self.viewer.add_image(
                    stack, name=f"{name0} {wname}", scale=(dz, px, px),
                    contrast_limits=self._limits(mid), **common))
        if output != OUT_MIP:
            self.viewer.dims.set_current_step(0, acq.n_planes // 2)
        self.viewer.scale_bar.visible = True
        self.viewer.reset_view()

    def _clear_layers(self):
        """Remove the mosaic layers this panel added (the user's other layers are kept)."""
        for layer in self._layers:
            if layer in self.viewer.layers:
                self.viewer.layers.remove(layer)
        self._layers = []

    @staticmethod
    def _limits(arr):
        a = np.asarray(arr)[::8, ::8]
        lo, hi = np.percentile(a, (0.5, 99.9))
        return (float(lo), float(max(hi, lo + 1)))

    # ------------------------------------------------------------------ export
    def _export(self):
        from qtpy.QtWidgets import QFileDialog

        if self.placement is None or self._busy:
            return
        default = str(self.acq.nd_path.with_name(self.acq.nd_path.stem + "_stitched.ims"))
        filters = "Imaris (*.ims);;OME-TIFF (*.ome.tif)"
        path, chosen = QFileDialog.getSaveFileName(None, "Export mosaic", default, filters)
        if not path:
            return
        is_ims = path.lower().endswith(".ims") or (
            chosen.startswith("Imaris") and not path.lower().endswith((".tif", ".tiff")))
        if is_ims and not path.lower().endswith(".ims"):
            path += ".ims"
        if not is_ims and not path.lower().endswith((".tif", ".tiff")):
            path += ".ome.tif"
        acq, pl, mode, reader, flat = self.acq, self.placement, self.blend.value, self.reader, self.flat
        fmt = "Imaris" if is_ims else "OME-TIFF"

        def job(report):
            prog = lambda k, n: report(f"Exporting {fmt}: plane {k}/{n}...", k, n)  # noqa: E731
            if is_ims:
                from .ims_writer import export_ims

                export_ims(path, acq, pl, reader, mode, flat=flat, progress=prog)
            else:
                export_ome_tiff(path, acq, pl, reader, mode, flat=flat, progress=prog)
            return path

        def done(p):
            self._print(f"Exported: {p}")
            self.status.value = "Export done"
            show_info(f"MetaMorph Stitcher: exported {Path(p).name}")
            self._set_busy(False)

        self._set_busy(True)
        self._print(f"Exporting to {path} ...")
        run_in_thread(job, self._on_progress, done, self._fail)

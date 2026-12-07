"""napari dock widget for stitching MetaMorph multi-position acquisitions."""

from __future__ import annotations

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

from .metamorph_io import PlaneReader, load_acquisition, wavelength_colormap
from .stitching import compute_placement, export_ome_tiff, fused_mip, lazy_mosaic

ORIENT_CHOICES = {
    "Auto (détection)": None,
    "X inversé (défaut MetaMorph/Leica)": (-1, 1, False),
    "Aucune inversion": (1, 1, False),
    "Y inversé": (1, -1, False),
    "X et Y inversés": (-1, -1, False),
}


class StitchWidget(Container):
    def __init__(self, napari_viewer):
        super().__init__(labels=True)
        self.viewer = napari_viewer
        self.reader = PlaneReader()
        self.acq = None
        self.placement = None

        self.file = FileEdit(label="Fichier .nd / .scan", filter="*.nd *.scan *.ND *.SCAN", mode="r")
        self.info = Label(label="Acquisition", value="—")
        self.stage_orient = ComboBox(label="Orientation platine", choices=list(ORIENT_CHOICES), value="X inversé (défaut MetaMorph/Leica)")
        self.register = CheckBox(label="Recaler sur les recouvrements", value=True)
        self.reg_channel = ComboBox(label="Canal de recalage", choices=[])
        self.z_stride = SpinBox(label="Pas en Z pour la MIP de recalage", value=2, min=1, max=50)
        self.max_shift = SpinBox(label="Correction max (px)", value=60, min=0, max=500)
        self.blend = ComboBox(label="Fusion", choices=["linear", "average", "max", "overwrite"], value="linear")
        self.output = ComboBox(label="Résultat", choices=["Pile 3D (paresseuse)", "MIP 2D"], value="Pile 3D (paresseuse)")
        self.run_btn = PushButton(text="Assembler")
        self.export_btn = PushButton(text="Exporter en OME-TIFF…", enabled=False)
        self.progress = ProgressBar(label="Progression", value=0, max=100)
        self.log = TextEdit(label="Journal", value="")
        self.log.native.setReadOnly(True)
        self.log.min_height = 160

        self.extend([
            self.file, self.info, self.stage_orient, self.register, self.reg_channel,
            self.z_stride, self.max_shift, self.blend, self.output, self.run_btn,
            self.export_btn, self.progress, self.log,
        ])
        self.file.changed.connect(self._on_file)
        self.run_btn.clicked.connect(self._run)
        self.export_btn.clicked.connect(self._export)

    # ------------------------------------------------------------------ utils
    def _print(self, msg: str):
        self.log.value = (self.log.value + "\n" + msg).strip()
        self.log.native.verticalScrollBar().setValue(self.log.native.verticalScrollBar().maximum())

    def _set_progress(self, k, n):
        self.progress.max = max(n, 1)
        self.progress.value = k

    def _on_file(self, path):
        path = Path(path)
        if not path.is_file():
            return
        try:
            self.reader.close()
            self.acq = load_acquisition(path)
        except Exception as e:  # noqa: BLE001
            self._print(f"Erreur de lecture : {e}")
            return
        a = self.acq
        self.reg_channel.choices = [f"w{i} – {n}" for i, n in enumerate(a.wavelengths, 1)]
        self.info.value = (
            f"{len(a.stage_indices)} tuiles {a.tile_shape[1]}×{a.tile_shape[0]} px, "
            f"{len(a.wavelengths)} canaux, {a.n_planes} plans Z ({a.z_step:g} µm), {a.pixel_size:g} µm/px"
        )
        self._print(f"Chargé : {path.name}")
        for s in a.stage_indices:
            t = a.tiles[1][s]
            self._print(f"  s{s} {t.label}: X={t.stage_x:.1f} Y={t.stage_y:.1f} µm")
        if a.excluded:
            self._print("Ignorées (pas la même calibration / Overview) : " + ", ".join(a.excluded))

    # ------------------------------------------------------------------ run
    def _run(self):
        if self.acq is None:
            self._print("Choisis d'abord un fichier .nd ou .scan.")
            return
        acq = self.acq
        ori = ORIENT_CHOICES[self.stage_orient.value]
        reg_ch = self.reg_channel.choices.index(self.reg_channel.value) + 1 if self.reg_channel.value else 1
        opts = dict(
            orientation=ori or (-1, 1, False),
            auto_orientation=ori is None,
            register=self.register.value,
            reg_channel=reg_ch,
            z_stride=self.z_stride.value,
            max_shift=self.max_shift.value,
        )
        mode, output = self.blend.value, self.output.value

        @thread_worker
        def work():
            msgs = []
            pl = compute_placement(
                acq, reader=self.reader, log=msgs.append,
                progress=lambda k, n: None, **opts,
            )
            result = None
            if output == "MIP 2D":
                result = [fused_mip(acq, pl, self.reader, w, mode) for w in sorted(acq.tiles)]
            return pl, msgs, result

        def done(ret):
            pl, msgs, result = ret
            for m in msgs:
                self._print(m)
            self.placement = pl
            Hm, Wm = pl.mosaic_shape
            self._print(f"Mosaïque : {Wm}×{Hm} px, orientation {pl.orientation}")
            self._add_layers(pl, mode, result)
            self.run_btn.enabled = True
            self.export_btn.enabled = True
            self.progress.value = self.progress.max

        self.run_btn.enabled = False
        self.progress.max = 0  # busy indicator
        self._print("Calcul du placement…")
        w = work()
        w.returned.connect(done)
        w.errored.connect(lambda e: (self._print(f"Erreur : {e}"), setattr(self.run_btn, "enabled", True)))
        w.start()

    def _add_layers(self, pl, mode, mip_result):
        acq = self.acq
        px, dz = acq.pixel_size, acq.z_step
        name0 = acq.nd_path.stem
        if mip_result is None:
            data = lazy_mosaic(acq, pl, self.reader, mode)
            for ci, w in enumerate(sorted(acq.tiles)):
                self.viewer.add_image(
                    data[ci], name=f"{name0} {acq.wavelengths[w - 1]}", scale=(dz, px, px),
                    colormap=wavelength_colormap(acq.wavelengths[w - 1]), blending="additive",
                    contrast_limits=self._limits(data[ci, acq.n_planes // 2]),
                )
        else:
            for img, w in zip(mip_result, sorted(acq.tiles)):
                self.viewer.add_image(
                    img, name=f"{name0} MIP {acq.wavelengths[w - 1]}", scale=(px, px),
                    colormap=wavelength_colormap(acq.wavelengths[w - 1]), blending="additive",
                    contrast_limits=self._limits(img),
                )
        self.viewer.scale_bar.visible = True

    @staticmethod
    def _limits(arr):
        a = np.asarray(arr)[::8, ::8]
        lo, hi = np.percentile(a, (0.5, 99.9))
        return (float(lo), float(max(hi, lo + 1)))

    # ------------------------------------------------------------------ export
    def _export(self):
        from qtpy.QtWidgets import QFileDialog

        if self.placement is None:
            return
        default = str(self.acq.nd_path.with_name(self.acq.nd_path.stem + "_stitched.ome.tif"))
        path, _ = QFileDialog.getSaveFileName(None, "Exporter la mosaïque", default, "OME-TIFF (*.ome.tif)")
        if not path:
            return
        acq, pl, mode = self.acq, self.placement, self.blend.value

        # export runs in a thread and reports progress through a queue
        @thread_worker
        def gen():
            import queue
            import threading

            q = queue.Queue()
            err = []

            def run():
                try:
                    export_ome_tiff(path, acq, pl, self.reader, mode, progress=lambda k, n: q.put((k, n)))
                except Exception as e:  # noqa: BLE001
                    err.append(e)
                q.put(None)

            threading.Thread(target=run, daemon=True).start()
            while (item := q.get()) is not None:
                yield item
            if err:
                raise err[0]
            return path

        self.export_btn.enabled = False
        self._print(f"Export vers {path} …")
        w = gen()
        w.yielded.connect(lambda kn: self._set_progress(*kn))
        w.returned.connect(lambda p: (self._print(f"Export terminé : {p}"), setattr(self.export_btn, "enabled", True)))
        w.errored.connect(lambda e: (self._print(f"Erreur export : {e}"), setattr(self.export_btn, "enabled", True)))
        w.start()

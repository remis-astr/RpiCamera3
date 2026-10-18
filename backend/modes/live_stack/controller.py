"""Contrôleur Live Stack — relie le moteur ciel profond à la caméra/fichiers
et à l'UI. Même patron que Lucky Stack (controller.py), mais empilement
incrémental continu : chaque frame alignée sur les étoiles s'ajoute au stack.

Sources :
  - **live** : capture caméra → debayer → align → stack incrémental.
  - **rejeu** : séquence de frames (SER Bayer, ou dossier de FITS mono/RGB)
    → même pipeline. Le ciel profond se capture d'ordinaire en poses longues
    (FITS/DNG), d'où le support d'un dossier de FITS en plus du SER.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from backend.capture.ser import SerReader
from backend.modes.live_stack.config import LiveStackConfig
from backend.modes.live_stack.engine import LiveStackEngine
from backend.processing.stretch import StretchParams, histogram, stretch_u8

log = logging.getLogger(__name__)


class LiveStackController:
    def __init__(self, storage, config: LiveStackConfig | None = None, bl_scale: float = 16.0):
        self.storage = storage
        self.config = config or LiveStackConfig()
        self.bl_scale = bl_scale
        self.engine = LiveStackEngine(self.config, bl_scale=bl_scale)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.mode: str | None = None
        self.last_jpeg: bytes | None = None
        # Dernier stack float (non étiré) — relu par le mode Galaxy, qui
        # applique son filtre de structure sur le stack en cours.
        self.last_rgb: np.ndarray | None = None
        # Étirement d'affichage propre au Live Stack (réglable à chaud ; ne
        # touche que l'aperçu/PNG, jamais le stack ni le FITS linéaires)
        self.stretch = StretchParams()
        self.hist: list[int] = []
        self.progress = {"seen": 0, "stacked": 0, "rejected": 0, "total": 0}

    # ── Live ─────────────────────────────────────────────────────────────
    def start_live(self, camera) -> None:
        if self.mode:
            raise RuntimeError("Live Stack déjà actif")
        self._reset()
        self.mode = "live"
        self._thread = threading.Thread(target=self._live_loop, args=(camera,),
                                        daemon=True, name="live-stack")
        self._thread.start()

    def _live_loop(self, camera) -> None:
        try:
            while not self._stop.is_set():
                arr, _meta = camera.capture_raw_array()
                state = self.engine.add_frame(arr)
                self._update(state)
        except Exception:
            log.exception("Boucle Live Stack interrompue")
        finally:
            self.mode = None

    # ── Rejeu ────────────────────────────────────────────────────────────
    def start_replay(self, path: str, bl_scale: float | None = None) -> None:
        if self.mode:
            raise RuntimeError("Live Stack déjà actif")
        self._reset()
        if bl_scale is not None:
            self.bl_scale = bl_scale
            self.engine = LiveStackEngine(self.config, bl_scale=bl_scale)
        self.mode = "replay"
        self._thread = threading.Thread(target=self._replay_loop, args=(Path(path),),
                                        daemon=True, name="live-replay")
        self._thread.start()

    def _replay_loop(self, path: Path) -> None:
        try:
            if path.suffix.lower() == ".ser":
                with SerReader(path) as r:
                    self.progress["total"] = r.n_frames
                    for i in range(r.n_frames):
                        if self._stop.is_set():
                            break
                        frame = r.frame(i)
                        state = (self.engine.add_rgb(frame.astype(np.float32)) if frame.ndim == 3
                                 else self.engine.add_frame(frame.astype(np.uint16)))
                        self._update(state)
            elif path.is_dir():   # dossier de FITS (poses longues ciel profond)
                from astropy.io import fits as _fits
                files = sorted(path.glob("*.fits"))
                self.progress["total"] = len(files)
                for f in files:
                    if self._stop.is_set():
                        break
                    with _fits.open(f) as hdul:
                        data = np.asarray(hdul[0].data)
                    if data.ndim == 2:   # mono/Bayer → traité comme RAW
                        state = self.engine.add_frame(data.astype(np.uint16))
                    else:
                        state = self.engine.add_rgb(data.astype(np.float32))
                    self._update(state)
        except Exception:
            log.exception("Rejeu Live Stack interrompu")
        finally:
            self.mode = None

    # ── Affichage + état ─────────────────────────────────────────────────
    def _update(self, state) -> None:
        self.progress["seen"] += 1
        self.progress["stacked"] = state.num_stacked
        if not state.last_accepted:
            self.progress["rejected"] += 1
        if state.stack_rgb is not None:
            self.last_rgb = state.stack_rgb
        if state.stack_rgb is not None and self.progress["seen"] % 2 == 0:
            self._render(state.stack_rgb)

    def _render(self, rgb: np.ndarray) -> np.ndarray:
        """Étire le stack avec les réglages courants → aperçu JPEG + histo."""
        img8 = stretch_u8(rgb, self.stretch)
        bgr = cv2.cvtColor(img8, cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
        with self._lock:
            if ok:
                self.last_jpeg = buf.tobytes()
            self.hist = histogram(img8)
        return bgr

    def set_stretch(self, **kwargs) -> dict:
        """Change l'étirement et ré-affiche tout de suite le dernier stack
        (utile aussi une fois l'empilement arrêté)."""
        self.stretch.update(**kwargs)
        rgb = self.last_rgb
        if rgb is not None:
            self._render(rgb)
        return self.stretch.as_dict()

    def save(self) -> dict:
        """PNG étiré (réglages courants) + FITS RGB float32 linéaire."""
        rgb = self.last_rgb
        if rgb is None:
            raise RuntimeError("aucun stack à sauver")
        from backend.capture.fits_writer import write_stack_fits

        png_path = self.storage.stack_path("live", "png")
        cv2.imwrite(str(png_path), cv2.cvtColor(stretch_u8(rgb, self.stretch), cv2.COLOR_RGB2BGR))
        fits_path = png_path.with_suffix(".fits")
        # Échelle d'entrée : [0,65535] en live (MSB ×16), ÷16/bl_scale en rejeu
        write_stack_fits(fits_path, rgb, full_scale=65535.0 * self.bl_scale / 16.0,
                         nstack=self.progress["stacked"], stackmod="live")
        return {"png": str(png_path.relative_to(self.storage.base)),
                "fits": str(fits_path.relative_to(self.storage.base))}

    def status(self) -> dict:
        return {"mode": self.mode, "active": self.mode is not None,
                "progress": dict(self.progress),
                "accepted": self.engine.accepted, "rejected": self.engine.rejected,
                "stretch": self.stretch.as_dict(), "hist": self.hist}

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)
        self.mode = None

    def _reset(self) -> None:
        self._stop.clear()
        self.engine.reset()
        self.last_jpeg = None
        self.last_rgb = None
        self.hist = []
        self.progress = {"seen": 0, "stacked": 0, "rejected": 0, "total": 0}

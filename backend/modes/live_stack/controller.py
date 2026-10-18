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


def _replay_bayer_info(path: Path) -> tuple[str, float, int]:
    """(motif Bayer, niveau de noir 16 bits, décalage vers 16 bits) d'une
    source de rejeu pour le moteur Multicam, qui attend du RAW justifié MSB.
    SER : vraies valeurs à la profondeur de l'en-tête ; dossier FITS : en-têtes
    de notre fits_writer (BAYERPAT, BITDEPTH, BLKLEVEL)."""
    from backend.capture.video import _BAYER_TO_COLOR_ID
    color_to_bayer = {v: k for k, v in _BAYER_TO_COLOR_ID.items()}
    if path.suffix.lower() == ".ser":
        with SerReader(path) as r:
            h = r.header
            return color_to_bayer.get(h.color_id, "RGGB"), 0.0, max(0, 16 - h.bit_depth)
    from astropy.io import fits as _fits
    first = next(iter(sorted(path.glob("*.fits"))), None)
    if first is None:
        return "RGGB", 0.0, 0
    hdr = _fits.getheader(first)
    shift = max(0, 16 - int(hdr.get("BITDEPTH", 16)))
    return (str(hdr.get("BAYERPAT", "RGGB")).strip() or "RGGB",
            float(hdr.get("BLKLEVEL", 0)) * (1 << shift), shift)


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

    # ── Moteur ───────────────────────────────────────────────────────────
    # "rpicamera3" : moteur Python d'origine (débayérisage + alignement
    # étoiles + mean/kappa-sigma) ; "multicam" : pipeline ciel profond de
    # Multicam exécuté sous Node (voir dso_node.py) — même résultat que les
    # pages Multicam du mode navigateur.
    engine_name = "rpicamera3"

    def use_engine(self, name: str, bayer: str = "RGGB", black16: float = 0.0,
                   input_shift: int = 0) -> None:
        old = self.engine
        if hasattr(old, "close"):
            old.close()
        self.engine_name = name
        if name == "multicam":
            from backend.modes.live_stack.dso_node import DsoNodeEngine
            self.engine = DsoNodeEngine(bayer=bayer, black16=black16, input_shift=input_shift)
        else:
            self.engine = LiveStackEngine(self.config, bl_scale=self.bl_scale)

    # ── Live ─────────────────────────────────────────────────────────────
    def start_live(self, camera) -> None:
        if self.mode:
            raise RuntimeError("Live Stack déjà actif")
        if self.engine_name == "multicam":
            self.use_engine("multicam", bayer=camera.bayer_pattern,
                            black16=float(camera.profile.black_level))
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
        if bl_scale is not None:
            self.bl_scale = bl_scale
        if self.engine_name == "multicam":
            bayer, black16, shift = _replay_bayer_info(Path(path))
            self.use_engine("multicam", bayer=bayer, black16=black16, input_shift=shift)
        elif bl_scale is not None:
            self.engine = LiveStackEngine(self.config, bl_scale=bl_scale)
        self._reset()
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
        full = 65535.0 if self.engine_name == "multicam" else 65535.0 * self.bl_scale / 16.0
        write_stack_fits(fits_path, rgb, full_scale=full,
                         nstack=self.progress["stacked"], stackmod="live")
        return {"png": str(png_path.relative_to(self.storage.base)),
                "fits": str(fits_path.relative_to(self.storage.base))}

    def status(self) -> dict:
        return {"mode": self.mode, "active": self.mode is not None,
                "progress": dict(self.progress),
                "accepted": self.engine.accepted, "rejected": self.engine.rejected,
                "engine": self.engine_name,
                "report": getattr(self.engine, "last_report", None),
                "stretch": self.stretch.as_dict(), "hist": self.hist}

    def release(self) -> None:
        """Libère le moteur (accumulateurs, processus Node du moteur
        Multicam) en gardant le dernier stack (last_rgb : aperçu et
        sauvegarde restent possibles) — appelé quand un autre mode démarre."""
        if self.mode is None:
            self.engine.reset()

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

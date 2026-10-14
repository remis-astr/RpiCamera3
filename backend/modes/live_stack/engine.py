"""Moteur Live Stack (ciel profond) — alignement sur étoiles + empilement
incrémental.

Par frame :
  RAW u16 → BL subtract + debayer (Halide) → align sur étoiles (aligneur
  porté de Rpicamera2, éprouvé) → empilement incrémental mean/kappa-sigma
  (stacker porté, accéléré Halide) → stack courant.

Contrairement au Lucky Stack (planétaire, grille de patches, sélection des
meilleures frames), le Live Stack empile TOUTES les frames alignées en
continu pour accumuler le signal du ciel profond — l'alignement se fait sur
les étoiles (translation/rotation), pas sur une grille.

Accepte aussi des frames déjà en RGB (SER couleur, tests) via add_rgb().
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import numpy as np

from backend.halide import bindings as hb
from backend.modes.live_stack.aligner import AdvancedAligner
from backend.modes.live_stack.config import LiveStackConfig
from backend.modes.live_stack.stacker import ImageStacker
from backend.modes.lucky_stack.engine import estimate_black_level

log = logging.getLogger(__name__)


@dataclass
class LiveStackState:
    stack_rgb: np.ndarray | None   # float32 (H,W,3), échelle d'entrée
    num_stacked: int
    last_accepted: bool
    last_params: dict


class LiveStackEngine:
    def __init__(self, config: LiveStackConfig | None = None, bl_scale: float = 16.0):
        """`bl_scale` : échelle du black level de la source (16.0 pour notre
        capteur pré-décalé MSB, 1.0 pour un SER externe) — voir
        backend.halide.bindings.raw_preprocess."""
        self.config = config or LiveStackConfig()
        self.bl_scale = bl_scale
        self.aligner = AdvancedAligner(self.config)
        self.stacker = ImageStacker(self.config)
        self._lock = threading.Lock()
        self._bl: tuple[float, float, float, float] | None = None
        self._bl_age = 0
        self.accepted = 0
        self.rejected = 0

    def add_frame(self, raw_u16: np.ndarray, r_gain: float = 1.0, b_gain: float = 1.0) -> LiveStackState:
        """Ingest une frame RAW Bayer : debayer puis empile."""
        if self._bl is None or self._bl_age >= 30:
            self._bl = estimate_black_level(raw_u16, self.bl_scale)
            self._bl_age = 0
        else:
            self._bl_age += 1
        bayer_bl, _ = hb.raw_preprocess(raw_u16, *self._bl, self.bl_scale)
        rgb = hb.debayer_f32(bayer_bl, r_gain, b_gain)
        return self.add_rgb(rgb)

    def add_rgb(self, rgb: np.ndarray) -> LiveStackState:
        """Ingest une frame déjà débayérisée (float32 H,W,3)."""
        t0 = time.perf_counter()
        with self._lock:
            aligned, params, ok = self.aligner.align(rgb.astype(np.float32))
            if ok:
                self.stacker.stack(aligned)
                self.accepted += 1
            else:
                self.rejected += 1
            stack = self.stacker.get_result()
            num = self.config.num_stacked
        log.debug("[LiveStack] frame %s en %.0fms (%d empilées)",
                  "acceptée" if ok else "rejetée", (time.perf_counter() - t0) * 1000, num)
        return LiveStackState(stack_rgb=stack, num_stacked=num, last_accepted=ok, last_params=params)

    def reset(self) -> None:
        with self._lock:
            self.aligner = AdvancedAligner(self.config)
            self.stacker.reset()
            self.accepted = self.rejected = 0

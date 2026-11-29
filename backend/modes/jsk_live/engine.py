"""Moteur JSK Live — HDR single-frame + débruitage, planétaire/lunaire.

Pipeline, par appel process_current() :
  empilement RAW 16 bits (fenêtre glissante ou cumul) → EMA optionnelle par
  dessus (traînées esthétiques des satellites, indépendante de l'empilement) →
  fusion HDR par LUT (noir soustrait, couleur intégrée) → debayer → débruitage.

Fusion HDR : n versions virtuelles de l'image, écrêtées à 1, 2, 4… diaphragmes
sous la saturation réelle (pleine échelle − noir), chacune ramenée à [0, 1],
puis moyennées avec un poids par niveau. Le résultat ne dépend que de la
valeur du pixel : c'est une LUT 16 bits → 8 bits recalculée à chaque réglage,
appliquée en une passe Halide (jsk_tonemap). Une médiane des niveaux revient à
choisir un seul niveau (ils sont toujours rangés dans le même ordre) : un poids
de 100 sur ce niveau et 0 ailleurs donne la même chose. Mertens (fusion
locale, non réductible à une LUT) est retiré : trop lent pour le direct.

Gains couleur et contraste (affines, ils commutent avec le debayer) sont
intégrés à la LUT, une par position Bayer : coût nul (70 ms en 4K appliqués
après le debayer).

Tout travaille sur l'échelle 16 bits : RAW 12 bits justifié MSB (×16) ou
ClearHDR vrai 16 bits, noir à 3200 dans les deux cas. Budget visé : < 150 ms
par image en 4K natif (mesures dans le commit), bien moins en 1080p.
"""
from __future__ import annotations

import threading

import cv2
import numpy as np

from backend.halide import bindings as hb
from backend.processing.hdr_fusion import FULL_SCALE, MAX_LEVELS, fusion_curve

ACCUM_MODES = ("window", "cumul")
DENOISE_TYPES = ["OFF", "Médiane 3×3", "Gaussien"]


def apply_denoise(image: np.ndarray, denoise_type: int, strength: int) -> np.ndarray:
    """0=OFF 1=médiane 3×3 2=gaussien (force 1-3 → noyau 3, 5, 7). Médiane
    5×5 et noyaux ≥ 9 retirés : > 150 ms par image en 4K (mesuré)."""
    if denoise_type == 1:
        return cv2.medianBlur(image, 3)
    if denoise_type == 2:
        k = 1 + 2 * max(1, min(3, int(strength)))
        return cv2.GaussianBlur(image, (k, k), 0)
    return image


class JSKLiveProcessor:
    def __init__(self):
        self.accum_mode = "window"
        self.stack_count = 1        # fenêtre : 1-20 images
        self.ema_enabled = False    # traînées : EMA posée sur l'empilement
        self.ema_alpha = 0.2        # EMA : poids de la nouvelle image (0,01-0,9)
        self.hdr_levels = 3         # 1 = linéaire, sinon niveaux espacés d'1 IL
        self.hdr_weights = [100] * MAX_LEVELS
        self.denoise_type = 0
        self.denoise_strength = 2
        self.bayer_pattern = cv2.COLOR_BayerRG2BGR
        self.cfa = "RGGB"           # couleurs des positions (0,0) (1,0) (0,1) (1,1)
        self.black = 3200.0         # noir, échelle 16 bits (posé par le contrôleur)
        self.bg_offset = 0.0        # fond retiré en plus du noir, échelle 16 bits
        # Couleur/contraste, intégrés à la LUT de fusion
        self.color_enabled = False
        self.r_gain = self.g_gain = self.b_gain = 1.0
        self.contrast = 1.0
        self._fusion_key = None
        self._fusion = None
        # Accumulation RAW (Bayer float32, échelle 16 bits)
        self._lock = threading.Lock()
        self._acc: np.ndarray | None = None
        self._buf: list[np.ndarray] = []   # fenêtre : images en cours (uint16)
        self._count = 0                    # cumul : nombre d'images
        self._updates = 0                  # fenêtre : recalcul exact périodique
        self._ema: np.ndarray | None = None  # traînées (Bayer float32, moyenne)

    @property
    def ready(self) -> bool:
        return self._acc is not None

    def configure(self, **kw) -> None:
        if kw.get("accum_mode") in ACCUM_MODES and kw["accum_mode"] != self.accum_mode:
            self.accum_mode = kw["accum_mode"]
            self.clear_buffer()
        if kw.get("stack_count") is not None:
            self.stack_count = max(1, min(20, int(kw["stack_count"])))
        if kw.get("ema_enabled") is not None and bool(kw["ema_enabled"]) != self.ema_enabled:
            self.ema_enabled = bool(kw["ema_enabled"])
            self._ema = None   # repart de l'empilement courant
        if kw.get("ema_alpha") is not None:
            self.ema_alpha = max(0.01, min(0.9, float(kw["ema_alpha"])))
        if kw.get("hdr_levels") is not None:
            self.hdr_levels = max(1, min(MAX_LEVELS, int(kw["hdr_levels"])))
        if kw.get("hdr_weights") is not None:
            w = [max(0, min(100, int(v))) for v in kw["hdr_weights"]][:MAX_LEVELS]
            self.hdr_weights = w + [100] * (MAX_LEVELS - len(w))
        if kw.get("bg_offset") is not None:
            self.bg_offset = max(0.0, float(kw["bg_offset"]))
        for k in ("denoise_type", "denoise_strength"):
            if kw.get(k) is not None:
                setattr(self, k, int(kw[k]))

    def clear_buffer(self) -> None:
        with self._lock:
            self._acc = None
            self._buf = []
            self._count = 0
            self._ema = None

    def add_raw_frame(self, frame: np.ndarray) -> None:
        """Accumule une image RAW uint16 (H, W) sur l'échelle 16 bits."""
        frame = np.ascontiguousarray(frame, dtype=np.uint16)
        with self._lock:
            if self._acc is not None and self._acc.shape != frame.shape:
                self._acc, self._buf, self._count, self._ema = None, [], 0, None
            if self._acc is None:
                self._acc = frame.astype(np.float32)
                self._buf = [frame] if self.accum_mode == "window" else []
                self._count = 1
            elif self.accum_mode == "cumul":
                hb.jsk_accum(self._acc, frame, None, 1.0, 1.0, 0.0)
                self._count += 1
            else:
                self._buf.append(frame)
                if len(self._buf) > self.stack_count:
                    hb.jsk_accum(self._acc, frame, self._buf.pop(0), 1.0, 1.0, 1.0)
                else:
                    hb.jsk_accum(self._acc, frame, None, 1.0, 1.0, 0.0)
                while len(self._buf) > self.stack_count:   # fenêtre réduite
                    hb.jsk_accum(self._acc, self._buf.pop(0), None, 1.0, -1.0, 0.0)
                self._updates += 1
                if self._updates % 2000 == 0:   # ajouts/retraits float32 : dérive d'arrondi
                    self._acc = np.sum(self._buf, axis=0, dtype=np.float32)
            if self.ema_enabled:   # une mise à jour par image reçue
                if self._ema is None:
                    self._ema = self._acc * np.float32(self._scale())
                else:
                    a = self.ema_alpha
                    hb.jsk_blend(self._ema, self._acc, 1.0 - a, a * self._scale())

    def _scale(self) -> float:
        if self.accum_mode == "window":
            return 1.0 / max(1, len(self._buf))
        return 1.0 / max(1, self._count)

    def _source(self) -> tuple[np.ndarray, float]:
        """Image affichée (Bayer float32) et son facteur vers la moyenne."""
        if self.ema_enabled and self._ema is not None:
            return self._ema, 1.0
        return self._acc, self._scale()

    def current_raw_mean(self) -> np.ndarray | None:
        """Image RAW affichée (empilement, ou EMA si active), uint16 sur
        l'échelle 16 bits (FITS)."""
        with self._lock:
            if self._acc is None:
                return None
            src, scale = self._source()
            return np.clip(src * scale + 0.5, 0, FULL_SCALE).astype(np.uint16)

    def _fusion_lut(self) -> np.ndarray:
        """LUT (4, 65536) uint8 : fusion, puis contraste et gain de la couleur
        de chaque position Bayer ; recalculée seulement si un réglage change."""
        dark = self.black + self.bg_offset
        color = (self.color_enabled, self.r_gain, self.g_gain, self.b_gain, self.contrast)
        key = (self.hdr_levels, tuple(self.hdr_weights[:self.hdr_levels]), dark, color, self.cfa)
        if key != self._fusion_key:
            v = fusion_curve(self.hdr_levels, self.hdr_weights, FULL_SCALE - dark) * 255.0
            luts = []
            for ch in self.cfa:
                x = v
                if self.color_enabled:
                    gain = {"R": self.r_gain, "G": self.g_gain, "B": self.b_gain}[ch]
                    x = ((v - 128.0) * self.contrast + 128.0) * gain
                luts.append(np.clip(np.rint(x), 0, 255).astype(np.uint8))
            self._fusion = np.ascontiguousarray(np.stack(luts))
            self._fusion_key = key
        return self._fusion

    def process_current(self) -> np.ndarray | None:
        """Fusion HDR → debayer → débruitage → LUT couleur, RGB uint8."""
        lut = self._fusion_lut()
        with self._lock:
            if self._acc is None:
                return None
            src, scale = self._source()
            bayer8 = hb.jsk_tonemap(src, lut, scale, self.black + self.bg_offset)
        rgb = cv2.cvtColor(bayer8, self.bayer_pattern)
        return apply_denoise(rgb, self.denoise_type, self.denoise_strength)

    def process(self, raw_frame: np.ndarray) -> np.ndarray | None:
        """add_raw_frame + process_current en un appel."""
        self.add_raw_frame(raw_frame)
        return self.process_current()

    # ── Couleur/contraste (intégrés à la LUT de fusion) ──────────────────
    def set_color(self, **kwargs) -> None:
        """Gains R/V/B au centième, contraste au dixième (LUT recalculée au besoin)."""
        for k in ("r_gain", "g_gain", "b_gain", "contrast"):
            if k in kwargs:
                setattr(self, k, max(0.5, min(2.0, float(kwargs[k]))))
        if "color_enabled" in kwargs:
            self.color_enabled = bool(kwargs["color_enabled"])

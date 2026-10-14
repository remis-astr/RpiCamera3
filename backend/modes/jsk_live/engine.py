"""Moteur JSK Live — HDR single-frame + débruitage, planétaire/lunaire.

Pipeline, par appel process_current() :
  moyenne RAW courante (accumulée frame par frame) → soustraction fond →
  HDR single-frame (génère des frames virtuelles en retirant des bits de
  poids fort, puis fusionne médiane/moyenne/Mertens) + debayer → débruitage
  → LUT couleur/contraste.

Porté quasi tel quel de Rpicamera2 (jsk_live.py) : l'utilisateur le juge
déjà optimisé, et le chemin critique (HDR+debayer, guided filter, médiane)
est entièrement Halide AOT dans notre .so — rien à réécrire, juste à
rebrancher sur la couche Halide partagée (backend/halide/bindings.py).

Trois modes d'accumulation RAW (avant HDR, pour que chaque frame capturée
contribue même si le thread de traitement est occupé) : fenêtre glissante,
EMA, cumulatif infini.
"""
from __future__ import annotations

import threading

import cv2
import numpy as np

from backend.halide import bindings as hb

# Indices méthode HDR / débruitage (conservés pour compat UI)
HDR_METHODS = ["OFF", "Median", "Mean", "Mertens"]
DENOISE_TYPES = ["OFF", "Bilateral", "Gaussian", "Median", "Guided"]
_HDR_NAME = {1: "median", 2: "mean"}   # hdr_method index → clé Halide


# ── HDR numpy (repli : Mertens, et Mean/Median hors variantes Halide) ────────

def hdr_compute_numpy(raw12: np.ndarray, method: str, bits_clip: int,
                      type_bayer: int, weights=None) -> np.ndarray:
    """HDR single-frame numpy/cv2 → RGB uint8. `method` ∈ {Median, Mean,
    Mertens}. Génère bits_clip+1 frames virtuelles par retrait de bits de
    poids fort, fusionne, puis debayer."""
    image_float = raw12.astype(np.float32)
    n = bits_clip + 1
    thresholds = [2 ** (12 - i) - 1 for i in range(n)]
    imgs = [(np.clip(image_float, 0, t) / t * 255.0).astype(np.uint8) for t in thresholds]

    w = [max(0, x) for x in (weights or [100] * n)[:n]]
    w_sum = sum(w) or float(n)
    w_norm = [x / w_sum for x in w] if sum(w) else [1.0 / n] * n

    if method == "Mertens":
        merged = cv2.createMergeMertens().process(imgs)
        gray = np.clip(merged * 255, 0, 255).astype(np.uint8)
    elif method == "Median":
        gray = np.median(np.stack(imgs, axis=0), axis=0).astype(np.uint8)
    elif method == "Mean":
        gray = np.average(np.stack(imgs, axis=0).astype(np.float32), axis=0,
                          weights=w_norm).astype(np.uint8)
    else:
        gray = (image_float / 4095.0 * 255.0).astype(np.uint8)
    return cv2.cvtColor(gray, type_bayer)


def hdr_bypass(raw12: np.ndarray, type_bayer: int) -> np.ndarray:
    """HDR OFF : 12→8 bits + debayer."""
    img8 = (raw12.astype(np.float32) / 4095.0 * 255.0).astype(np.uint8)
    return cv2.cvtColor(img8, type_bayer)


def apply_denoise(image: np.ndarray, denoise_type: int, strength: int) -> np.ndarray:
    """0=OFF 1=Bilateral 2=Gaussian 3=Median 4=Guided(Halide)."""
    if denoise_type == 0:
        return image
    if denoise_type == 1:
        d = 5 + strength
        s = 10 + strength * 8
        return cv2.bilateralFilter(image, d, s, s)
    if denoise_type == 2:
        ksize = 3 + (strength // 2) * 2
        ksize += (ksize % 2 == 0)
        return cv2.GaussianBlur(image, (ksize, ksize), 0)
    if denoise_type == 3:
        return hb.jsk_denoise_median3x3(image)
    if denoise_type == 4:
        # eps mappé depuis strength : 1→25 (bords préservés), 5→200, 10→800
        eps = 25.0 * (1.6 ** (strength - 1))
        try:
            return hb.jsk_denoise_guided(image, eps=eps)
        except Exception:
            d = 5 + strength
            s = 10 + strength * 8
            return cv2.bilateralFilter(image, d, s, s)
    return image


class JSKLiveProcessor:
    def __init__(self):
        self.stack_count = 1        # 1-10 (fenêtre) ; 11 = cumulatif ∞
        self.hdr_bits_clip = 2      # 0-3
        self.hdr_method = 1         # 0=OFF 1=Median 2=Mean 3=Mertens
        self.denoise_type = 0
        self.denoise_strength = 5
        self.hdr_weights = [100, 100, 100, 100]
        self.bayer_pattern = cv2.COLOR_BayerRG2BGR
        self.bg_offset = 0          # 0-1000 ADU 12-bit
        # Couleur/contraste par LUT
        self.color_enabled = False
        self.r_gain = self.g_gain = self.b_gain = 1.0
        self.contrast = 1.0
        self._lut_dirty = True
        self._lut = (None, None, None)
        # Accumulation RAW
        self._lock = threading.Lock()
        self._raw_buf: list[np.ndarray] = []
        self._raw_sum: np.ndarray | None = None
        self.use_ema = False
        self._ema: np.ndarray | None = None
        self.use_cumul = False
        self._cumul_sum: np.ndarray | None = None
        self._cumul_count = 0

    @property
    def ready(self) -> bool:
        if self.use_cumul:
            return self._cumul_count > 0
        if self.use_ema:
            return self._ema is not None
        return bool(self._raw_buf)

    def clear_buffer(self) -> None:
        with self._lock:
            self._raw_buf = []
            self._raw_sum = None
            self._ema = None
            self._cumul_sum = None
            self._cumul_count = 0

    def add_raw_frame(self, raw_frame: np.ndarray) -> None:
        """Accumule une frame RAW 12-bit (main thread, O(H×W))."""
        rf = raw_frame
        rf_f = rf.astype(np.float32)
        with self._lock:
            if self.use_cumul:
                rf_d = rf_f.astype(np.float64)
                if self._cumul_sum is None or self._cumul_sum.shape != rf_d.shape:
                    self._cumul_sum = rf_d.copy()
                    self._cumul_count = 1
                else:
                    self._cumul_sum += rf_d
                    self._cumul_count += 1
                return
            if self.use_ema:
                alpha = 2.0 / (self.stack_count + 1)
                if self._ema is None or self._ema.shape != rf_f.shape:
                    self._ema = rf_f.copy()
                else:
                    self._ema += alpha * (rf_f - self._ema)
                return
            # Fenêtre glissante
            if self._raw_sum is not None and self._raw_sum.shape != rf_f.shape:
                self._raw_sum = None
                self._raw_buf = []
            self._raw_buf.append(rf)
            while len(self._raw_buf) > self.stack_count:
                oldest = self._raw_buf.pop(0)
                if self._raw_sum is not None:
                    self._raw_sum -= oldest.astype(np.float32)
            self._raw_sum = rf_f.copy() if self._raw_sum is None else self._raw_sum + rf_f

    def _current_raw_mean(self) -> np.ndarray | None:
        with self._lock:
            if self.use_cumul:
                if not self._cumul_count:
                    return None
                return np.clip(self._cumul_sum / self._cumul_count, 0, 4095).astype(np.uint16)
            if self.use_ema:
                if self._ema is None:
                    return None
                return np.clip(self._ema, 0, 4095).astype(np.uint16)
            if self._raw_sum is None or not self._raw_buf:
                return None
            return np.clip(self._raw_sum / len(self._raw_buf), 0, 4095).astype(np.uint16)

    def process_current(self) -> np.ndarray | None:
        """HDR → debayer → denoise → LUT sur la moyenne RAW courante."""
        raw_mean = self._current_raw_mean()
        if raw_mean is None:
            return None

        if self.bg_offset > 0:
            raw_mean = np.clip(raw_mean.astype(np.int32) - self.bg_offset, 0, 4095).astype(np.uint16)

        # HDR + debayer
        if self.hdr_method == 0 or self.hdr_bits_clip == 0:
            rgb = hdr_bypass(raw_mean, self.bayer_pattern)
        else:
            rgb = None
            key = _HDR_NAME.get(self.hdr_method)
            if key is not None:
                try:
                    rgb = hb.jsk_hdr(raw_mean, key, self.hdr_bits_clip, self.hdr_weights)
                except Exception:
                    rgb = None
            if rgb is None:  # Mertens, ou combinaison sans variante Halide
                rgb = hdr_compute_numpy(raw_mean, HDR_METHODS[self.hdr_method],
                                        self.hdr_bits_clip, self.bayer_pattern, self.hdr_weights)

        rgb = apply_denoise(rgb, self.denoise_type, self.denoise_strength)
        return self._apply_color_contrast(rgb)

    def process(self, raw_frame: np.ndarray) -> np.ndarray | None:
        """add_raw_frame + process_current en un appel."""
        self.add_raw_frame(raw_frame)
        return self.process_current()

    # ── Couleur/contraste (LUT) ──────────────────────────────────────────
    def _build_luts(self) -> None:
        x = (np.arange(256, dtype=np.float32) - 128.0) * self.contrast + 128.0
        self._lut = (
            np.clip(x * self.r_gain, 0, 255).astype(np.uint8),
            np.clip(x * self.g_gain, 0, 255).astype(np.uint8),
            np.clip(x * self.b_gain, 0, 255).astype(np.uint8),
        )
        self._lut_dirty = False

    def _apply_color_contrast(self, image: np.ndarray) -> np.ndarray:
        if not self.color_enabled:
            return image
        if self._lut_dirty:
            self._build_luts()
        lr, lg, lb = self._lut
        return cv2.merge([cv2.LUT(image[:, :, 0], lr),
                          cv2.LUT(image[:, :, 1], lg),
                          cv2.LUT(image[:, :, 2], lb)])

    def set_color(self, **kwargs) -> None:
        """Réglages couleur/contraste au dixième — marque les LUT à recalculer."""
        for k in ("r_gain", "g_gain", "b_gain", "contrast"):
            if k in kwargs:
                setattr(self, k, max(0.5, min(2.0, float(kwargs[k]))))
                self._lut_dirty = True
        if "color_enabled" in kwargs:
            self.color_enabled = bool(kwargs["color_enabled"])

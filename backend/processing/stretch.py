"""Étirement d'affichage des stacks — implémentation unique, réglages par mode.

Chaque mode garde SES paramètres (StretchParams) : le planétaire, le ciel
profond et la galaxie ne s'étirent pas pareil. Ce module ne fait que le
calcul, porté de stretch.py de Rpicamera2 (gamma/percentile, asinh, GHS).

Principe : après normalisation par percentiles (noir/blanc), chaque méthode
est une courbe 1D monotone de [0,1] dans [0,1]. On l'échantillonne une fois
en LUT (LUT_SIZE points) puis on indexe — le GHS par pixel de Rpicamera2
(float64, 4 régions masquées) coûtait > 1 s par image 1080p sur le Pi.

L'étirement est global (mêmes bornes pour R, V, B) : il préserve la balance
des couleurs du stack. Les percentiles sont estimés sur un sous-échantillon.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

LUT_SIZE = 4096
METHODS = ("gamma", "asinh", "ghs")


@dataclass
class StretchParams:
    method: str = "gamma"      # gamma | asinh | ghs
    black_pct: float = 1.0     # percentile ramené au noir
    white_pct: float = 99.8    # percentile ramené au blanc
    gamma: float = 0.5         # gamma (méthode gamma)
    asinh_factor: float = 10.0 # force asinh (5-50 typique)
    ghs_D: float = 3.0         # GHS : force de l'étirement
    ghs_b: float = 0.13        # GHS : intensité locale
    ghs_SP: float = 0.2        # GHS : point de symétrie
    ghs_LP: float = 0.0        # GHS : protection des ombres (≤ SP)
    ghs_HP: float = 1.0        # GHS : protection des hautes lumières (≥ SP)

    def update(self, **kwargs) -> None:
        for k, v in kwargs.items():
            if v is not None and hasattr(self, k):
                setattr(self, k, v)
        if self.method not in METHODS:
            self.method = "gamma"

    def as_dict(self) -> dict:
        return asdict(self)


# ── Courbes 1D sur [0,1] ─────────────────────────────────────────────────
def _ghs_curve(x: np.ndarray, D: float, b: float, SP: float, LP: float, HP: float) -> np.ndarray:
    """Generalized Hyperbolic Stretch (ghsastro.co.uk), formulation de
    Rpicamera2 : T de base selon b, symétrie autour de SP, segments
    linéaires de protection sous LP et au-dessus de HP, normalisé [0,1]."""
    eps = 1e-10
    if abs(D) < eps:
        return x
    LP = max(0.0, min(LP, SP))
    HP = max(SP, min(HP, 1.0))

    def T(v):
        v = np.asarray(v, dtype=np.float64)
        if abs(b + 1.0) < eps:
            return np.log1p(D * v)
        if b < 0:
            return (1.0 - np.power(np.maximum(1.0 - b * D * v, eps), (b + 1.0) / b)) / (D * (b + 1.0))
        if abs(b) < eps:
            return 1.0 - np.exp(-D * v)
        if abs(b - 1.0) < eps:
            return 1.0 - 1.0 / (1.0 + D * v)
        return 1.0 - np.power(np.maximum(1.0 + b * D * v, eps), -1.0 / b)

    def Tp(v):
        v = np.asarray(v, dtype=np.float64)
        if abs(b + 1.0) < eps:
            return D / (1.0 + D * v)
        if b < 0:
            return np.power(np.maximum(1.0 - b * D * v, eps), 1.0 / b)
        if abs(b) < eps:
            return D * np.exp(-D * v)
        if abs(b - 1.0) < eps:
            return D / np.power(1.0 + D * v, 2)
        return D * np.power(np.maximum(1.0 + b * D * v, eps), -(1.0 / b + 1.0))

    t2_lp, t2p_lp = float(-T(SP - LP)), float(Tp(SP - LP))
    t3_hp, t3p_hp = float(T(HP - SP)), float(Tp(HP - SP))
    y = np.empty_like(x, dtype=np.float64)
    m1 = x < LP
    m2 = (x >= LP) & (x < SP)
    m3 = (x >= SP) & (x < HP)
    m4 = x >= HP
    y[m1] = t2p_lp * (x[m1] - LP) + t2_lp
    y[m2] = -T(SP - x[m2])
    y[m3] = T(x[m3] - SP)
    y[m4] = t3p_hp * (x[m4] - HP) + t3_hp
    y0 = t2p_lp * (0.0 - LP) + t2_lp
    y1 = t3p_hp * (1.0 - HP) + t3_hp
    if abs(y1 - y0) < eps:
        return x
    return (y - y0) / (y1 - y0)


def curve(p: StretchParams) -> np.ndarray:
    """LUT float32 [0,1] (LUT_SIZE points) de la méthode choisie."""
    x = np.linspace(0.0, 1.0, LUT_SIZE)
    if p.method == "asinh":
        f = max(float(p.asinh_factor), 1e-3)
        y = np.arcsinh(x * f) / np.arcsinh(f)
    elif p.method == "ghs":
        y = _ghs_curve(x, p.ghs_D, p.ghs_b, p.ghs_SP, p.ghs_LP, p.ghs_HP)
    else:
        y = np.power(x, max(float(p.gamma), 1e-3))
    return np.clip(y, 0.0, 1.0).astype(np.float32)


# ── Application ──────────────────────────────────────────────────────────
def stretch_u8(rgb: np.ndarray, p: StretchParams | None = None) -> np.ndarray:
    """Image linéaire (échelle quelconque) → uint8 étiré, même forme."""
    p = p or StretchParams()
    sample = rgb[::4, ::4] if rgb.ndim >= 2 and min(rgb.shape[:2]) >= 64 else rgb
    lo, hi = np.percentile(sample, (p.black_pct, p.white_pct))
    span = max(float(hi - lo), 1e-6)
    lut8 = np.round(curve(p) * 255.0).astype(np.uint8)
    idx = (rgb.astype(np.float32) - lo) * ((LUT_SIZE - 1) / span)
    np.clip(idx, 0, LUT_SIZE - 1, out=idx)
    return lut8[idx.astype(np.intp)]


def histogram(img8: np.ndarray, bins: int = 64) -> list[int]:
    """Histogramme de luminance d'une image étirée (pour l'UI)."""
    lum = img8.mean(axis=2) if img8.ndim == 3 else img8
    h, _ = np.histogram(lum[::2, ::2], bins=bins, range=(0, 256))
    return h.tolist()

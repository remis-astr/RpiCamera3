"""Fusion HDR pondérée par niveaux écrêtés (JSK Live, Galaxy).

n versions virtuelles de l'image, écrêtées à 0, 1, 2… diaphragmes sous la
saturation (noir retiré), chacune ramenée à [0, 1], moyennées avec un poids
par niveau (0-100). Le résultat ne dépend que de la valeur du pixel : c'est
une courbe de tons, appliquée par LUT.

  - JSK : sur l'empilement, LUT 16 → 8 bits (engine.py, Halide jsk_tonemap).
  - Galaxy : sur CHAQUE image RAW avant l'empilement du Live Stack, comme
    Rpicamera2 (hdr_mean_raw_bayer), qui faisait ressortir très vite les
    galaxies : LUT 16 → 16 bits qui garde le noir en place, pour que le
    moteur d'empilement reçoive le même format qu'avant.
"""
from __future__ import annotations

import numpy as np

FULL_SCALE = 65535.0
MAX_LEVELS = 8


def fusion_curve(levels: int, weights, white: float) -> np.ndarray:
    """Courbe 65536 → [0, 1] de la fusion pondérée, pour des valeurs déjà
    débarrassées du noir ; `white` = saturation (pleine échelle − noir)."""
    x = np.arange(65536, dtype=np.float64)
    white = max(white, 1.0)
    if levels <= 1:
        return np.minimum(x / white, 1.0)
    w = np.array([max(0.0, float(v)) for v in list(weights)[:levels]]
                 + [100.0] * max(0, levels - len(weights)), dtype=np.float64)
    if w.sum() <= 0:
        w[:] = 1.0
    f = np.zeros_like(x)
    for i, wi in enumerate(w):
        if wi:
            t = white / 2 ** i
            f += wi * np.minimum(x, t) / t
    return f / w.sum()


def frame_fusion_lut16(levels: int, weights, black16: float) -> np.ndarray:
    """LUT 65536 → uint16 pour une image RAW sur l'échelle 16 bits : le noir
    reste à `black16`, la saturation à 65535, la fusion entre les deux ; sous
    le noir, valeurs inchangées (le bruit n'est pas écrêté, la moyenne de
    l'empilement n'est pas biaisée vers le haut)."""
    black = int(round(black16))
    white = FULL_SCALE - black
    curve = fusion_curve(levels, weights, white)
    v = np.arange(65536)
    above = np.clip(v - black, 0, 65535)
    out = np.where(v < black, v, black + curve[above] * white)
    return np.clip(np.rint(out), 0, 65535).astype(np.uint16)

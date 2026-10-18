"""Accentuation par ondelettes « à trous » (type Registax) — portée de
Multicam (web/stacker.js : _atrousBlur / applyWavelets), même sémantique et
mêmes plages de réglage, pour que les deux modes distants donnent le même
rendu à réglages égaux :

  L' = L + Σ_j [(1 + a_j)·d_j' − d_j]   (d_j = détail de la couche j,
                                         d_j' = d_j débruité pour j = 0)

sur la luminance ; le même ΔL est ajouté aux trois canaux (couleur
préservée, bruit chromatique non amplifié). Débruitage : seuil doux de la
couche 1 à `denoise` × σ du bruit (MAD/0.6745). Seul le cadre englobant
l'objet (> 3 % du max) est calculé.

Le flou B3-spline séparable (1-4-6-4-1, pas 2^j, bords répliqués) est fait
par cv2.sepFilter2D avec un noyau dilaté plutôt qu'en boucles.
"""
from __future__ import annotations

import cv2
import numpy as np

N_LAYERS = 4
_B3 = np.array([1, 4, 6, 4, 1], dtype=np.float32) / 16.0


def _atrous_blur(img: np.ndarray, step: int) -> np.ndarray:
    k = np.zeros(4 * step + 1, dtype=np.float32)
    k[::step] = _B3
    return cv2.sepFilter2D(img, cv2.CV_32F, k, k, borderType=cv2.BORDER_REPLICATE)


def apply_wavelets(rgb: np.ndarray, amounts, denoise: float = 0.0) -> np.ndarray:
    """rgb float (H, W, 3), échelle quelconque, linéaire → nouveau tableau
    accentué (ou `rgb` tel quel si rien à faire)."""
    amounts = [float(a) for a in amounts][:N_LAYERS]
    if not any(a != 0 for a in amounts) and not denoise > 0:
        return rgb
    lum = (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).astype(np.float32)
    ys, xs = np.nonzero(lum > 0.03 * float(lum.max()))
    if ys.size == 0:
        return rgb
    h, w = lum.shape
    m = 4 << len(amounts)   # marge couvrant le support des niveaux à trous
    y0, y1 = max(0, ys.min() - m), min(h, ys.max() + m + 1)
    x0, x1 = max(0, xs.min() - m), min(w, xs.max() + m + 1)
    cur = lum[y0:y1, x0:x1].copy()
    delta = np.zeros_like(cur)
    for j, a in enumerate(amounts):
        nxt = _atrous_blur(cur, 1 << j)
        d0 = cur - nxt
        t = 0.0
        if j == 0 and denoise > 0:
            t = denoise * float(np.median(np.abs(d0.ravel()[::16]))) / 0.6745
        if a != 0 or t > 0:
            d = np.sign(d0) * np.maximum(np.abs(d0) - t, 0.0) if t > 0 else d0
            delta += (1.0 + a) * d - d0
        cur = nxt
    out = rgb.astype(np.float32, copy=True)
    out[y0:y1, x0:x1] = np.maximum(out[y0:y1, x0:x1] + delta[:, :, None], 0.0)
    return out

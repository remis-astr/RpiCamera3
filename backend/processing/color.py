"""Retouches de couleur pour l'affichage (aperçu + PNG ; les FITS restent
bruts) : gains de balance des blancs calculés sur le stack linéaire, puis
saturation et contraste local CLAHE sur l'image 8 bits déjà étirée.

La saturation mélange chaque pixel avec sa luminance (Rec. 601) : la
luminosité ne bouge pas, seule l'intensité des couleurs change. Le CLAHE
ne touche que la clarté L de l'espace Lab, pour accentuer les détails
(bandes de Jupiter, cratères) sans dériver les teintes.
"""
from __future__ import annotations

import cv2
import numpy as np


def gray_world_gains(rgb: np.ndarray, min_pixels: int = 200) -> tuple[float, float]:
    """Gains (R, B) qui rendent neutre la moyenne de l'OBJET (stack linéaire,
    niveau de noir retiré) : pixels au-dessus de 30 % du haut de l'image en
    vert, pour ne pas mesurer le fond noir autour d'une planète. Si l'objet
    remplit le champ (Lune, Soleil), c'est toute l'image."""
    g = rgb[..., 1]
    sample = g[::4, ::4] if min(g.shape) >= 64 else g
    mask = g > 0.3 * float(np.percentile(sample, 99.5))
    if int(mask.sum()) < min_pixels:
        mask = np.ones_like(g, dtype=bool)
    r_m, g_m, b_m = (float(rgb[..., c][mask].mean()) for c in range(3))
    clip = lambda v: float(min(4.0, max(0.25, v)))
    return clip(g_m / max(r_m, 1e-6)), clip(g_m / max(b_m, 1e-6))


def saturate_u8(rgb8: np.ndarray, amount: float) -> np.ndarray:
    """amount : 1 = inchangé, 0 = niveaux de gris, > 1 = plus saturé."""
    if abs(amount - 1.0) < 1e-3:
        return rgb8
    img = rgb8.astype(np.float32)
    luma = img @ np.float32([0.299, 0.587, 0.114])
    out = luma[..., None] + (img - luma[..., None]) * np.float32(amount)
    return np.clip(out, 0, 255).astype(np.uint8)


def clahe_u8(rgb8: np.ndarray, clip: float, tiles: int = 8) -> np.ndarray:
    """clip : limite de contraste CLAHE (0 = désactivé) ; tiles : nombre de
    tuiles par côté (plus = plus local)."""
    if clip <= 0:
        return rgb8
    lab = cv2.cvtColor(rgb8, cv2.COLOR_RGB2LAB)
    clahe = cv2.createCLAHE(clipLimit=float(clip), tileGridSize=(int(tiles), int(tiles)))
    lum = lab[..., 0]
    eq = clahe.apply(lum).astype(np.float32)
    # Fondu selon la clarté locale : le CLAHE égalise aussi le fond de ciel
    # (bruit remonté en gris, anneau sombre autour du disque) — on ne
    # l'applique pleinement que sur l'objet, pas du tout sur le fond noir.
    w = cv2.GaussianBlur(lum.astype(np.float32), (0, 0), 3.0)
    w = np.clip((w - 20.0) / 40.0, 0.0, 1.0)
    lab[..., 0] = np.clip(lum + (eq - lum) * w, 0, 255).astype(np.uint8)
    return cv2.cvtColor(lab, cv2.COLOR_LAB2RGB)

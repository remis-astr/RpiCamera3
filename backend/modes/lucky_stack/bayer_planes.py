"""Décomposition Bayer RGGB ↔ 4 plans couleur demi-résolution.

Pourquoi : le champ de déplacement de l'alignement multi-points est
sub-pixel (contrairement à l'ancien décalage global, toujours pair en
espace Bayer pour préserver la mosaïque — voir _shift_bayer dans l'ancien
lucky_raw.py). Un warp sub-pixel direct sur l'image Bayer entière
interpolerait entre pixels de couleurs différentes et détruirait le
motif. Solution : séparer les 4 plans couleur (chacun une grille régulière
demi-résolution, sans motif à préserver), appliquer le même champ de
déplacement demi-résolution à chacun indépendamment (ils bougent
ensemble, c'est la même scène), stacker dans ce domaine 4-plans, et ne
recomposer en mosaïque Bayer qu'à la toute fin — cohérent avec la
philosophie RAW du projet : débayérisation unique, en fin de pipeline.
"""
from __future__ import annotations

import numpy as np


def split_rggb(bayer: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """bayer (H,W) RGGB → (R, G1, G2, B), chacun (H/2, W/2)."""
    r  = bayer[0::2, 0::2]
    g1 = bayer[0::2, 1::2]
    g2 = bayer[1::2, 0::2]
    b  = bayer[1::2, 1::2]
    return r, g1, g2, b


def merge_rggb(r: np.ndarray, g1: np.ndarray, g2: np.ndarray, b: np.ndarray) -> np.ndarray:
    """(R, G1, G2, B) chacun (H/2, W/2) → bayer (H,W) RGGB."""
    h2, w2 = r.shape
    bayer = np.empty((h2 * 2, w2 * 2), dtype=r.dtype)
    bayer[0::2, 0::2] = r
    bayer[0::2, 1::2] = g1
    bayer[1::2, 0::2] = g2
    bayer[1::2, 1::2] = b
    return bayer

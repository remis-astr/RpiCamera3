"""Grille de points d'alignement (AP) — portage de createAPGrid/
filterAPsByQuality (stacker.js, Multicam).

Volontairement PAS celle de l'ancien ap_stacker.py de Rpicamera2 (grille
centrée sur un disque détecté, pensée planète/lune) : Multicam couvre toute
l'image d'une grille régulière, sans hypothèse de forme de cible — plus
simple, et ça a été l'algorithme validé sur les vraies frames Jupiter (voir
ncc_align_pipeline.cpp). Le filtrage par variance élimine de toute façon les
patches de ciel vide, ce qui fait l'essentiel du travail qu'une détection de
disque apporterait pour un usage planétaire.
"""
from __future__ import annotations

import numpy as np

PATCH_SIZE = 20


def build_grid(width: int, height: int, patch_size: int = PATCH_SIZE) -> np.ndarray:
    """Positions (x, y) en grille régulière, espacement 50% si l'image est
    assez grande (>=500px du petit côté), pas d'overlap sinon — seuils
    identiques à Multicam."""
    min_dim = min(width, height)
    spacing = patch_size if min_dim < 500 else patch_size // 2
    margin_x = (width % spacing) // 2 + patch_size // 2
    margin_y = (height % spacing) // 2 + patch_size // 2

    ys = np.arange(margin_y, height - patch_size // 2, spacing)
    xs = np.arange(margin_x, width - patch_size // 2, spacing)
    if len(xs) == 0 or len(ys) == 0:
        return np.array([[width // 2, height // 2]], dtype=np.int32)
    gx, gy = np.meshgrid(xs, ys)
    return np.stack([gx.ravel(), gy.ravel()], axis=1).astype(np.int32)


def filter_by_quality(positions: np.ndarray, ref: np.ndarray, full_scale: float,
                       patch_size: int = PATCH_SIZE,
                       min_mean: float = 5.0, min_contrast: float = 0.02) -> np.ndarray:
    """Rejette les AP sur fond plat/noir — reproduit exactement le critère
    Multicam `mean >= 5 && std/255 >= 0.02`, PAS un coefficient de variation
    (std/mean) : c'est std rapporté à la pleine échelle du capteur
    (`full_scale`), un seuil de contraste absolu indépendant du niveau de
    signal local, pas une variation relative. Multicam travaille en 0-255
    (full_scale=255, min_mean=5 ADU 8-bit) ; nos données G1 sont en espace
    CSI-2 ×16 (full_scale = 4095*16 pour un capteur 12 bits BL-soustrait,
    min_mean à l'échelle correspondante — l'appelant doit passer les deux
    cohérents avec les données réellement en entrée)."""
    half = patch_size // 2
    h, w = ref.shape
    kept = []
    for x, y in positions:
        x0, y0 = x - half, y - half
        if x0 < 0 or y0 < 0 or x0 + patch_size > w or y0 + patch_size > h:
            continue
        patch = ref[y0:y0 + patch_size, x0:x0 + patch_size]
        mean = float(patch.mean())
        std = float(patch.std())
        if mean < min_mean:
            continue
        if std / full_scale < min_contrast:
            continue
        kept.append((x, y))
    if not kept:
        return positions
    return np.array(kept, dtype=np.int32)

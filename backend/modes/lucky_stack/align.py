"""Alignement multi-points — deux back-ends, interface commune.

Les deux calculent la MÊME chose : pour chaque point d'alignement, le
décalage sub-pixel qui maximise la corrélation croisée normalisée (NCC)
entre le patch de référence et la frame, dans une fenêtre de recherche.

- "cv2" (défaut) : cv2.matchTemplate(TM_CCOEFF_NORMED) + argmax +
  raffinement parabolique. TM_CCOEFF_NORMED EST la NCC. Code SIMD
  hautement optimisé d'OpenCV.
- "halide" : notre pipeline ncc_align (voir ncc_align_pipeline.cpp),
  validé brute-force contre une référence Python.

Pourquoi cv2 par défaut alors qu'on a écrit le Halide : mesuré sur un
stack de 50 frames Jupiter réelles, les deux donnent une netteté finale
identique (0.02061 vs 0.02058) mais cv2 est 2.5× plus rapide (1.6s vs
4.1s pour le stack complet). Les désaccords par-AP entre les deux (quelques
patches ambigus, faible contraste) sont lissés par le champ de déplacement
IDW qui moyenne sur tous les AP et pondère par qualité — ils ne changent
pas le résultat. Le Halide reste dans l'arbre : il a prouvé la correction
de l'algorithme (erreur 5.6e-5 vs brute-force) et sert de back-end
alternatif / référence. Le score de netteté et le pré-traitement RAW,
eux, restent en Halide : là, les passes NEON fusionnées battent numpy.
"""
from __future__ import annotations

import cv2
import numpy as np

from backend.modes.lucky_stack import halide_bindings as hb


def _parabolic(res: np.ndarray, gx: int, gy: int, peak: float) -> tuple[float, float]:
    """Raffinement sub-pixel parabolique sur la carte de score `res` autour
    du pic entier (gx, gy). Identique au raffinement du pipeline Halide."""
    def g(a: int, b: int) -> float:
        if 0 <= a < res.shape[1] and 0 <= b < res.shape[0]:
            return float(res[b, a])
        return -1.0

    sdx = sdy = 0.0
    if 0 < gx < res.shape[1] - 1:
        left, right = g(gx - 1, gy), g(gx + 1, gy)
        d = left - 2 * peak + right
        if abs(d) > 1e-4:
            sdx = float(np.clip(0.5 * (left - right) / d, -0.5, 0.5))
    if 0 < gy < res.shape[0] - 1:
        up, down = g(gx, gy - 1), g(gx, gy + 1)
        d = up - 2 * peak + down
        if abs(d) > 1e-4:
            sdy = float(np.clip(0.5 * (up - down) / d, -0.5, 0.5))
    return sdx, sdy


def align_cv2(ref: np.ndarray, frame: np.ndarray, ap_x: np.ndarray, ap_y: np.ndarray,
              patch_size: int, search_radius: int,
              offset: tuple[int, int] = (0, 0)) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Alignement multi-points via cv2.matchTemplate. ref/frame float32 même
    forme ; ap_x/ap_y positions. Retourne (dx, dy, quality) float32, décalage
    frame→ref. quality=0 si la fenêtre de recherche déborde du cadre.

    `offset` (ox, oy) : décalage global prédit de la frame (recentrage sur le
    disque, voir engine.disc_center) — la fenêtre est centrée sur ap+offset,
    le rayon ne couvre plus que la turbulence, pas la dérive du suivi."""
    ox, oy = int(offset[0]), int(offset[1])
    half = patch_size // 2
    win = patch_size + 2 * search_radius
    h, w = frame.shape
    n = len(ap_x)
    dx = np.zeros(n, dtype=np.float32)
    dy = np.zeros(n, dtype=np.float32)
    quality = np.zeros(n, dtype=np.float32)

    ref32 = np.ascontiguousarray(ref, dtype=np.float32)
    frame32 = np.ascontiguousarray(frame, dtype=np.float32)

    for k in range(n):
        ax, ay = int(ap_x[k]), int(ap_y[k])
        x0, y0 = ax + ox - half - search_radius, ay + oy - half - search_radius
        if x0 < 0 or y0 < 0 or x0 + win > w or y0 + win > h:
            continue
        tmpl = ref32[ay - half:ay - half + patch_size, ax - half:ax - half + patch_size]
        search = frame32[y0:y0 + win, x0:x0 + win]
        res = cv2.matchTemplate(search, tmpl, cv2.TM_CCOEFF_NORMED)
        _, peak, _, (gx, gy) = cv2.minMaxLoc(res)
        sdx, sdy = _parabolic(res, gx, gy, peak)
        dx[k] = (gx - search_radius) + sdx + ox
        dy[k] = (gy - search_radius) + sdy + oy
        quality[k] = peak
    return dx, dy, quality


def align_halide(ref: np.ndarray, frame: np.ndarray, ap_x: np.ndarray, ap_y: np.ndarray,
                 patch_size: int, search_radius: int,
                 offset: tuple[int, int] = (0, 0)) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Alignement multi-points via le pipeline Halide ncc_align (sans
    décalage prédit : le pipeline ne le prend pas, repli sur cv2 sinon)."""
    if offset != (0, 0):
        return align_cv2(ref, frame, ap_x, ap_y, patch_size, search_radius, offset)
    return hb.ncc_align(ref, frame, ap_x, ap_y, patch_size, search_radius)


_BACKENDS = {"cv2": align_cv2, "halide": align_halide}


def get_aligner(backend: str = "cv2"):
    try:
        return _BACKENDS[backend]
    except KeyError:
        raise ValueError(f"back-end d'alignement inconnu: {backend!r} (attendu: {list(_BACKENDS)})") from None

"""Champ de déplacement dense par interpolation IDW (Inverse Distance
Weighting, Shepard 1968) à partir des vecteurs sparse par AP.

Porté depuis ap_stacker.py (Rpicamera2, DisplacementFieldBuilder) — algo
générique indépendant de toute détection de disque, repris tel quel.
Résolution basse (grid_step), puis upsampling bilinéaire plein cadre.
Matrice de poids précalculée une fois par géométrie d'APs, réutilisée pour
toutes les frames d'un même stack (produit matrice-vecteur, pas de recalcul
des distances à chaque frame).
"""
from __future__ import annotations

import cv2
import numpy as np


class DisplacementFieldBuilder:
    # grid_step=8 : testé optimal sur Jupiter réel — un pas plus grossier
    # (16, 24) est à la fois plus lent (upsampling cv2.resize sur un plus
    # grand facteur) ET moins net (champ de turbulence sous-échantillonné),
    # mesuré 0.0206 @ step=8 contre 0.0198 @ step=16.
    def __init__(self, idw_power: float = 2.0, grid_step: int = 8):
        self.idw_power = idw_power
        self.grid_step = grid_step
        self._cache_key = None
        self._weights_norm: np.ndarray | None = None
        self._valid_mask: np.ndarray | None = None
        self._gw = self._gh = 0
        self._xx: np.ndarray | None = None
        self._yy: np.ndarray | None = None

    def precompute(self, height: int, width: int, ap_positions: np.ndarray,
                   ap_quality: np.ndarray, min_quality: float = 0.05) -> bool:
        valid = ap_quality > min_quality
        if not np.any(valid):
            self._valid_mask = valid
            self._weights_norm = None
            return False

        cache_key = (height, width, tuple(map(tuple, ap_positions)), tuple(valid.tolist()))
        if cache_key == self._cache_key:
            return True
        self._cache_key = cache_key
        self._valid_mask = valid

        valid_pos = ap_positions[valid]
        step = self.grid_step
        gw = (width + step - 1) // step
        gh = (height + step - 1) // step
        self._gw, self._gh = gw, gh

        gx = (np.arange(gw) * step + step // 2).astype(np.float32)
        gy = (np.arange(gh) * step + step // 2).astype(np.float32)
        gx2d, gy2d = np.meshgrid(gx, gy)

        pts_flat = np.stack([gx2d.ravel(), gy2d.ravel()], axis=1)
        diff = pts_flat[:, np.newaxis, :] - valid_pos[np.newaxis, :, :]
        dist2 = (np.sum(diff ** 2, axis=-1) + 1.0).astype(np.float32)

        weights = (1.0 / dist2) ** (self.idw_power / 2.0)
        w_sum = np.maximum(weights.sum(axis=1, keepdims=True), 1e-10)
        self._weights_norm = (weights / w_sum).astype(np.float32)

        self._xx, self._yy = np.meshgrid(np.arange(width, dtype=np.float32),
                                          np.arange(height, dtype=np.float32))
        return True

    def build_remap(self, height: int, width: int, ap_positions: np.ndarray,
                     ap_dx: np.ndarray, ap_dy: np.ndarray, ap_quality: np.ndarray,
                     min_quality: float = 0.05) -> tuple[np.ndarray, np.ndarray]:
        xx = self._xx if self._xx is not None else np.meshgrid(
            np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32))[0]
        yy = self._yy if self._yy is not None else np.meshgrid(
            np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32))[1]

        valid = ap_quality > min_quality
        if not np.any(valid):
            return xx, yy

        valid_dx = ap_dx[valid].astype(np.float32)
        valid_dy = ap_dy[valid].astype(np.float32)

        if (self._weights_norm is not None and self._valid_mask is not None
                and np.array_equal(valid, self._valid_mask) and self._gw > 0):
            w = self._weights_norm
            dx_grid = (w @ valid_dx).reshape(self._gh, self._gw)
            dy_grid = (w @ valid_dy).reshape(self._gh, self._gw)
        else:
            valid_pos = ap_positions[valid]
            step = self.grid_step
            gw = (width + step - 1) // step
            gh = (height + step - 1) // step
            gx = (np.arange(gw) * step + step // 2).astype(np.float32)
            gy = (np.arange(gh) * step + step // 2).astype(np.float32)
            gx2d, gy2d = np.meshgrid(gx, gy)
            pts = np.stack([gx2d.ravel(), gy2d.ravel()], axis=1)
            diff = pts[:, np.newaxis, :] - valid_pos[np.newaxis, :, :]
            dist2 = (np.sum(diff ** 2, axis=-1) + 1.0).astype(np.float32)
            w = (1.0 / dist2) ** (self.idw_power / 2.0)
            w = (w / np.maximum(w.sum(axis=1, keepdims=True), 1e-10)).astype(np.float32)
            dx_grid = (w @ valid_dx).reshape(gh, gw)
            dy_grid = (w @ valid_dy).reshape(gh, gw)

        disp_x = cv2.resize(dx_grid, (width, height), interpolation=cv2.INTER_LINEAR)
        disp_y = cv2.resize(dy_grid, (width, height), interpolation=cv2.INTER_LINEAR)
        return xx + disp_x, yy + disp_y

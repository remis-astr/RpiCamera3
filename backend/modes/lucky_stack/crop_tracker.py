"""Suivi de la planète par la fenêtre du capteur (Lucky live, disque entier).

Le crop matériel de l'IMX585 se déplace en plein flux (driver : Crop X/Y
Offset → PIX_HST/PIX_VST, pris en compte dès la trame suivante, sans image
perdue — mesuré le 2026-12-08 avec tools/test_imx585_crop_move.py). On peut
donc garder une petite fenêtre rapide (300-500 i/s) sur une planète qui
dérive : quand le disque s'écarte du centre, la fenêtre le rattrape.

Le moteur n'a rien à savoir des déplacements : en mode disque il recentre
chaque image sur son propre barycentre, en surface par corrélation de
phase. Les quelques images qui suivent un déplacement sont écartées (empilement
et SER), par prudence : à haute cadence on n'a pas pu exclure une image lue
à cheval sur les deux positions.

Pas de suivi en cible « surface » (Lune, Soleil : pas de disque) ; en
« auto », seulement quand un disque entier a été vu.
"""
from __future__ import annotations

import logging
import time

import cv2
import numpy as np

log = logging.getLogger(__name__)

MEASURE_S = 0.1          # une mesure de position au plus tous les 100 ms
CONFIRM = 3              # mesures consécutives hors zone morte avant de bouger
SETTLE_S = 0.5           # délai minimal entre deux déplacements
SKIP_AFTER_MOVE = 3      # images écartées après un déplacement
EDGE_GRACE_S = 3.0       # disque au bord : rattrapé s'il était entier il y a peu
STEP = 4                 # pas du driver (phase Bayer conservée)


def locate_disc(raw: np.ndarray) -> tuple[float, float, bool, float] | None:
    """Barycentre (x, y) en px natifs de la zone brillante, si elle touche le
    bord, et son aire (px demi-résolution). Image demi-résolution = moyenne
    des quadruplets Bayer (indépendante de l'ordre des couleurs). None s'il
    n'y a pas d'objet net au-dessus du fond."""
    half = cv2.resize(raw.astype(np.float32), (raw.shape[1] // 2, raw.shape[0] // 2),
                      interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(half, (0, 0), 2.0)
    bg = float(np.median(small))
    peak = float(small.max())
    noise = 1.4826 * float(np.median(np.abs(half[::4, ::4] - bg))) + 1e-3
    if peak - bg < 10 * noise:
        return None
    mask = small > bg + 0.3 * (peak - bg)
    m = cv2.moments(mask.astype(np.uint8), binaryImage=True)
    if m["m00"] < 16:
        return None
    edge = bool(mask[0, :].any() or mask[-1, :].any() or mask[:, 0].any() or mask[:, -1].any())
    cx, cy = m["m10"] / m["m00"], m["m01"] / m["m00"]
    return 2 * cx + 0.5, 2 * cy + 0.5, edge, float(m["m00"])


class CropTracker:
    def __init__(self, camera, target_fn) -> None:
        """`target_fn()` donne la cible courante du moteur (auto/disc/surface),
        modifiable pendant le live."""
        self.camera = camera
        self._target = target_fn
        self.enabled = False
        self.state = "arrêté"
        self.moves = 0
        self.skipped = 0
        self.error = (0, 0)          # écart du disque au centre (px natifs)
        self._t_measure = 0.0
        self._t_move = 0.0
        self._t_whole = -1e9          # dernier disque entier vu
        self._streak = 0
        self._skip = 0

    def set_enabled(self, on: bool) -> None:
        self.enabled = bool(on)
        self._streak = 0
        self.state = "en attente" if on else "arrêté"

    def on_frame(self, raw: np.ndarray) -> bool:
        """À appeler pour chaque image RAW du live, avant de l'ingérer :
        False = image à écarter (juste après un déplacement)."""
        if self._skip:
            self._skip -= 1
            self.skipped += 1
            return False
        if not self.enabled:
            return True
        now = time.monotonic()
        if now - self._t_measure < MEASURE_S:
            return True
        self._t_measure = now
        if self._target() == "surface":
            self.state = "inactif (cible surface)"
            return True
        reason = self.camera.crop_move_available()
        if reason:
            self.state = "indisponible : " + reason
            return True
        found = locate_disc(raw)
        if found is None:
            self.state = "pas de disque détecté"
            self._streak = 0
            return True
        x, y, edge, _area = found
        h, w = raw.shape[:2]
        ex, ey = x - w / 2, y - h / 2
        self.error = (int(round(ex)), int(round(ey)))
        if edge:
            # Disque coupé (barycentre tiré vers l'intérieur) : rattrapé tout
            # de suite s'il était entier il y a peu — sinon c'est la Lune ou
            # le Soleil en gros plan, qu'on ne poursuit pas.
            if now - self._t_whole > EDGE_GRACE_S:
                self.state = "objet plus grand que la fenêtre : pas de suivi"
                return True
            urgent = True
        else:
            self._t_whole = now
            urgent = False
        dead = max(16.0, 0.08 * min(w, h))
        if not urgent and abs(ex) <= dead and abs(ey) <= dead:
            self._streak = 0
            self.state = "suit (centré)"
            return True
        self._streak += 1
        if not urgent and self._streak < CONFIRM:
            return True
        if now - self._t_move < SETTLE_S:
            return True
        # La fenêtre va vers le disque : décalage = écart, au pas du driver
        dx, dy = (int(round(e / STEP)) * STEP for e in (ex, ey))
        try:
            done = self.camera.move_crop_live(dx, dy)
        except Exception as exc:
            self.state = f"erreur : {exc}"
            log.warning("Suivi Lucky : déplacement refusé (%s)", exc)
            self.enabled = False
            return True
        self._streak = 0
        if done == (0, 0):
            self.state = "bord du capteur atteint"
            return True
        self.moves += 1
        self._t_move = now
        self._skip = SKIP_AFTER_MOVE
        self.state = "suit"
        log.info("Suivi Lucky : fenêtre décalée de %s → %s", done, self.camera.crop_offset)
        return True

    def status(self) -> dict:
        return {"enabled": self.enabled, "state": self.state, "moves": self.moves,
                "skipped": self.skipped, "error": list(self.error),
                "offset": list(self.camera.crop_offset)}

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
import threading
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
        # Appelable depuis plusieurs fils (présélection de /ws/raw : jusqu'à
        # 3 images en calcul) : un seul mesure à la fois, les autres passent.
        self._busy = threading.Lock()
        self._skip_lock = threading.Lock()
        self._move_ns = (0, 0)        # écritures du dernier déplacement (monotonic ns)

    def set_enabled(self, on: bool) -> None:
        self.enabled = bool(on)
        self._streak = 0
        self.state = "en attente" if on else "arrêté"

    def _frame_ns(self) -> float:
        """Durée de trame (ns) : la pose, ou la cadence maximale du mode si
        elle est plus lente."""
        cam = self.camera
        fps = cam.frame_rate_max(cam.current_raw_mode) or 0
        return max(cam.exposure_us * 1e3, 1e9 / fps if fps else 0.0)

    def in_move(self, ts_ns: int, count: bool = True) -> bool:
        """L'image d'horodatage `ts_ns` (SensorTimestamp, horloge monotone)
        a-t-elle pu être prise pendant le dernier déplacement ? De une trame
        avant la 1re écriture à deux trames après la dernière."""
        t0, t1 = self._move_ns
        if not t1:
            return False
        f = self._frame_ns()
        if t0 - f <= ts_ns <= t1 + 2 * f:
            if count:
                with self._skip_lock:
                    self.skipped += 1
            return True
        return False

    def on_frame(self, raw: np.ndarray, ts_ns: int | None = None) -> bool:
        """À appeler pour chaque image RAW du live, avant de l'utiliser :
        False = image à écarter (prise pendant un déplacement).

        `ts_ns` (SensorTimestamp, horloge monotone) : images traitées dans
        le désordre (plusieurs fils) — on écarte celles qui commencent entre
        une trame avant la 1re écriture et deux trames après la dernière.
        Sans horodatage : les SKIP_AFTER_MOVE images suivantes."""
        if ts_ns:
            if self.in_move(ts_ns):
                return False
        else:
            with self._skip_lock:
                if self._skip:
                    self._skip -= 1
                    self.skipped += 1
                    return False
        self.measure(raw)
        return True

    def measure(self, raw: np.ndarray) -> None:
        """Mesure la position du disque et déplace la fenêtre au besoin (au
        plus tous les MEASURE_S, un seul fil à la fois)."""
        if not self.enabled:
            return
        now = time.monotonic()
        if now - self._t_measure < MEASURE_S or not self._busy.acquire(blocking=False):
            return
        try:
            self._t_measure = now
            self._measure(raw, now)
        finally:
            self._busy.release()

    def _measure(self, raw: np.ndarray, now: float) -> bool:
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
        # Zone morte : 8 % de la fenêtre, entre 16 et 40 px (une grande zone
        # laissait la planète s'écarter de ~80 px avant de bouger)
        dead = min(40.0, max(16.0, 0.08 * min(w, h)))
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
            t0 = time.monotonic_ns()
            done = self.camera.move_crop_live(dx, dy)
            if done != (0, 0):
                self._move_ns = (t0, time.monotonic_ns())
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
        with self._skip_lock:
            self._skip = SKIP_AFTER_MOVE
        self.state = "suit"
        log.info("Suivi Lucky : fenêtre décalée de %s → %s", done, self.camera.crop_offset)
        return True

    def status(self) -> dict:
        return {"enabled": self.enabled, "state": self.state, "moves": self.moves,
                "skipped": self.skipped, "error": list(self.error),
                "offset": list(self.camera.crop_offset)}

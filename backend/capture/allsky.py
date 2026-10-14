"""AllSky — capture continue non surveillée avec régulation auto-gain.

AllSky = un Timelapse (voir timelapse.py) + un contrôleur qui ajuste le gain
pour maintenir une luminosité moyenne cible, image après image (le ciel
passe du crépuscule à la nuit noire : le gain doit suivre tout seul).

Contrôleur porté de Rpicamera2 (libastrostack/allsky.py, AllskyMeanController),
inspiré de l'algorithme "mean target" du projet AllSky
(https://github.com/AllskyTeam/allsky) : mesure la luminosité moyenne d'une
ROI centrale (50%), proportionnel vers la cible, lissage par historique.
Adapté pour mesurer directement un array (pas un fichier).
"""
from __future__ import annotations

import logging

import cv2
import numpy as np

from backend.capture.timelapse import TimelapseConfig, TimelapseSession

log = logging.getLogger(__name__)


class AllskyMeanController:
    def __init__(self, mean_target: float = 0.30, mean_threshold: float = 0.05,
                 min_gain: float = 1.0, max_gain: float = 64.0, history_size: int = 3):
        self.mean_target = mean_target
        self.mean_threshold = mean_threshold
        self.min_gain = min_gain
        self.max_gain = max_gain
        self.history_size = history_size
        self._history: list[float] = []

    @staticmethod
    def measure_mean(gray_or_rgb: np.ndarray) -> float:
        """Luminosité moyenne [0,1] de la ROI centrale (50%)."""
        img = gray_or_rgb
        if img.ndim == 3:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        h, w = img.shape
        y0, x0 = h // 4, w // 4
        roi = img[y0:y0 + h // 2, x0:x0 + w // 2]
        scale = 255.0 if img.dtype == np.uint8 else float(np.iinfo(img.dtype).max)
        return float(np.mean(roi)) / scale

    def update(self, current_gain: float, measured_mean: float | None) -> float:
        """Nouveau gain selon l'écart à la cible (proportionnel, lissé)."""
        if measured_mean is None:
            return current_gain
        self._history.append(measured_mean)
        if len(self._history) > self.history_size:
            self._history.pop(0)
        smoothed = float(np.mean(self._history)) if len(self._history) >= 2 else measured_mean

        deviation = self.mean_target - smoothed
        if abs(deviation) < self.mean_threshold:
            return current_gain
        if smoothed > 0.01:
            factor = float(np.clip(1.0 + deviation * 2.0, 0.5, 2.0))
        else:
            factor = 2.0   # très sombre → monter vite
        return float(np.clip(current_gain * factor, self.min_gain, self.max_gain))

    def reset(self) -> None:
        self._history = []


class AllSkySession:
    """Timelapse non surveillé avec auto-gain. Réutilise TimelapseSession ;
    n'ajoute que la boucle de régulation via le hook before_capture."""

    def __init__(self, camera, interval_s: float = 30.0,
                 controller: AllskyMeanController | None = None,
                 save_jpeg: bool = True, save_fits: bool = False):
        self.camera = camera
        self.controller = controller or AllskyMeanController()
        self._gain = getattr(camera, "_last_gain", self.controller.min_gain)
        cfg = TimelapseConfig(interval_s=interval_s, save_jpeg=save_jpeg, save_fits=save_fits)
        self.session = TimelapseSession(camera, cfg)
        self.session.before_capture = self._adjust_gain
        self._last_mean: float | None = None

    def _adjust_gain(self, session: TimelapseSession) -> None:
        # Mesure sur la dernière frame capturée (saute la 1re : pas encore d'image)
        if self._last_mean is not None:
            new_gain = self.controller.update(self._gain, self._last_mean)
            if abs(new_gain - self._gain) > 1e-3:
                self.camera.set_gain(new_gain)
                self._gain = new_gain
                log.debug("[AllSky] gain → %.1f (moyenne %.3f, cible %.2f)",
                          new_gain, self._last_mean, self.controller.mean_target)
        # Mesure la frame courante pour le prochain cycle
        jpeg = self.camera.capture_preview_jpeg(60)
        arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
        self._last_mean = self.controller.measure_mean(arr)

    def start(self):
        self.controller.reset()
        return self.session.start()

    def stop(self) -> None:
        self.session.stop()

    @property
    def state(self):
        return self.session.state

    @property
    def gain(self) -> float:
        return self._gain

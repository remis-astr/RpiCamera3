"""Contrôleur Collimation — détection des cercles Newton sur le flux preview.

Contrairement aux modes de traitement (Lucky/Live/JSK), la collimation n'a
pas besoin du RAW : elle travaille sur l'image ISP déjà produite par la
boucle preview (dernier JPEG, décodé ~10 ms). On ne met donc PAS la preview
en pause et on ne se dispute pas le capteur avec elle.

Sources :
  - **live** : dernier JPEG de la preview caméra.
  - **fichier** : une photo de la galerie (test/réglage sans télescope) —
    redétectée en boucle, ce qui fait converger le lissage temporel.

Le dessin est fait côté UI (overlay SVG) à partir des cercles renvoyés en
coordonnées de l'image source, ce qui permet aussi le placement manuel.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from backend.modes.collimation.detector import (CIRCLE_LABELS, CIRCLE_ORDER,
                                                CollimationDetector)

log = logging.getLogger(__name__)

LOOP_PERIOD_S = 0.1   # cadence de la preview (10 fps)


class CollimationController:
    def __init__(self, jpeg_getter=None):
        # Renvoie le dernier JPEG de la preview (ou None)
        self._jpeg_getter = jpeg_getter
        self.detector = CollimationDetector()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.source: str | None = None        # 'live' | 'file' | None
        self.source_name: str | None = None
        self._file_rgb: np.ndarray | None = None
        self._last_jpeg: bytes | None = None
        self.size: tuple[int, int] | None = None   # (w, h) de l'image analysée
        self.detect_ms = 0
        self.frames = 0

    # ── Cycle de vie ─────────────────────────────────────────────────────
    def start_live(self) -> None:
        with self._lock:
            self.source, self.source_name = "live", "Preview caméra"
            self._file_rgb = None
            self.frames = 0
        self._ensure_thread()

    def start_file(self, path: Path) -> None:
        bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError(f"image illisible: {path.name}")
        with self._lock:
            self.source, self.source_name = "file", path.name
            self._file_rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            self.size = (bgr.shape[1], bgr.shape[0])
            self.frames = 0
        self._ensure_thread()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        with self._lock:
            self.source = None

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="collimation")
            self._thread.start()

    def _next_frame(self) -> np.ndarray | None:
        if self.source == "file":
            return self._file_rgb
        jpeg = self._jpeg_getter() if self._jpeg_getter else None
        if jpeg is None or jpeg is self._last_jpeg:
            return None   # pas de nouvelle image preview
        self._last_jpeg = jpeg
        bgr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        return None if bgr is None else cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                frame = self._next_frame()
                if frame is not None:
                    with self._lock:
                        self.detector.detect(frame)
                        self.size = (frame.shape[1], frame.shape[0])
                        self.frames += 1
                    self.detect_ms = int(self.detector._last_detect_time * 1000)
            except Exception:
                log.exception("Détection collimation en échec")
            time.sleep(max(0.0, LOOP_PERIOD_S - (time.monotonic() - t0)))

    # ── Réglages ─────────────────────────────────────────────────────────
    def configure(self, sensitivity: int | None = None, detect_interval: int | None = None,
                  circles: dict | None = None) -> None:
        d = self.detector
        with self._lock:
            if sensitivity is not None:
                d.set_sensitivity(sensitivity)
            if detect_interval is not None:
                d.set_detect_interval(detect_interval)
            for name, cfg in (circles or {}).items():
                if name not in CIRCLE_ORDER:
                    continue
                if cfg.get("enabled") is not None:
                    d.set_circle_enabled(name, cfg["enabled"])
                if cfg.get("min_pct") is not None or cfg.get("max_pct") is not None:
                    cur = d.circle_config[name]
                    d.set_circle_radius_range(name, cfg.get("min_pct", cur["min_pct"]),
                                              cfg.get("max_pct", cur["max_pct"]))

    def lock(self, name: str, locked: bool) -> None:
        with self._lock:
            self.detector.set_circle_locked(name, locked)

    def place(self, name: str, cx: float, cy: float, r: float) -> None:
        """Placement manuel (coords image source) — fige le cercle."""
        with self._lock:
            self.detector.set_circle_enabled(name, True)
            self.detector.set_circle_position(name, cx, cy, r)

    # ── État ─────────────────────────────────────────────────────────────
    def status(self) -> dict:
        d = self.detector
        with self._lock:
            cfg = d.get_circle_config()
            circles = {}
            for name in CIRCLE_ORDER:
                c = d.circles.get(name)
                circles[name] = {
                    "label": CIRCLE_LABELS[name],
                    "enabled": cfg[name]["enabled"],
                    "min_pct": cfg[name]["min_pct"], "max_pct": cfg[name]["max_pct"],
                    "locked": d.is_circle_locked(name),
                    "circle": None if c is None else [int(c[0]), int(c[1]), int(c[2])],
                    "ecc_px": d.eccentricities.get(name),
                }
            score = d.get_collimation_score()
        return {"source": self.source, "source_name": self.source_name,
                "active": self.source is not None,
                "size": None if self.size is None else list(self.size),
                "frames": self.frames, "detect_ms": self.detect_ms,
                "detect_interval": d.detect_interval, "sensitivity": d._sensitivity,
                "score": score, "circles": circles, "order": list(CIRCLE_ORDER)}

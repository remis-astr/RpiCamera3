"""Timelapse — acquisition séquentielle sur intervalle, sessions horodatées.

Pattern repris de Multicam : une session = un dossier horodaté
(YYYYMMDD_HHMMSS) + un session_info.json, une tâche de fond qui capture sur
intervalle jusqu'à une fin (durée, nombre de frames, ou heure de fin), chaque
frame sauvée en JPEG (preview ISP) et/ou FITS (RAW linéaire). Le JPEG sert
d'aperçu de session ; le FITS préserve les données pour un stacking ultérieur.

Thread (comme la preview et le recorder vidéo) : non bloquant pour l'API.
Sert aussi de moteur de capture au mode AllSky (voir allsky.py), qui ajoute
une régulation auto-gain par-dessus.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from backend.capture.fits_writer import fits_black_level, true_values, write_fits

log = logging.getLogger(__name__)

# Défaut autonome (usage hors app). Les routes passent le dossier du Storage
# centralisé (backend/storage.py : <base>/timelapse/).
TIMELAPSE_DIR = Path.home() / "rpicamera3" / "timelapse"


@dataclass
class TimelapseConfig:
    interval_s: float = 30.0          # intervalle entre captures
    max_frames: int = 0               # 0 = illimité (jusqu'à stop/durée)
    duration_s: float = 0.0           # 0 = illimité
    save_jpeg: bool = True
    save_fits: bool = False
    jpeg_quality: int = 90


@dataclass
class TimelapseState:
    session_id: str
    session_dir: str
    frame_count: int = 0
    running: bool = True
    last_jpeg_path: str | None = None


class TimelapseSession:
    def __init__(self, camera, config: TimelapseConfig | None = None,
                 base_dir: Path = TIMELAPSE_DIR):
        self.camera = camera
        self.config = config or TimelapseConfig()
        self.base_dir = base_dir
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # Hooks optionnels (AllSky) : avant chaque capture (ajuste le gain),
        # fournisseur du JPEG (empilement/étirement au lieu de la preview
        # brute), et fin de session (assemblage de la vidéo).
        self.before_capture = None
        self.jpeg_provider = None
        self.on_finish = None
        self.state: TimelapseState | None = None

    def start(self) -> TimelapseState:
        session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        session_dir = self.base_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "session_info.json").write_text(json.dumps({
            "started_at": datetime.now().isoformat(),
            "interval_s": self.config.interval_s,
            "save_jpeg": self.config.save_jpeg,
            "save_fits": self.config.save_fits,
        }))
        self.state = TimelapseState(session_id=session_id, session_dir=str(session_dir))
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(session_dir,),
                                        daemon=True, name="timelapse")
        self._thread.start()
        return self.state

    def _loop(self, session_dir: Path) -> None:
        cfg = self.config
        t_end = (time.monotonic() + cfg.duration_s) if cfg.duration_s > 0 else None
        try:
            while not self._stop.is_set():
                if t_end is not None and time.monotonic() >= t_end:
                    break
                if cfg.max_frames and self.state.frame_count >= cfg.max_frames:
                    break
                t0 = time.monotonic()
                if self.before_capture is not None:
                    try:
                        self.before_capture(self)
                    except Exception:
                        log.exception("before_capture hook a échoué")
                self._capture_one(session_dir)
                # Intervalle mesuré du DÉBUT de capture (cadence régulière)
                sleep = cfg.interval_s - (time.monotonic() - t0)
                if sleep > 0:
                    self._stop.wait(sleep)
        except Exception:
            log.exception("Boucle timelapse interrompue")
        finally:
            self.state.running = False
            log.info("Timelapse terminé: %d frames → %s", self.state.frame_count, session_dir)
            if self.on_finish is not None:
                try:
                    self.on_finish(self)
                except Exception:
                    log.exception("on_finish hook a échoué")

    def _capture_one(self, session_dir: Path) -> None:
        idx = self.state.frame_count
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if self.config.save_jpeg:
            jpeg = (self.jpeg_provider() if self.jpeg_provider is not None
                    else self.camera.capture_preview_jpeg(self.config.jpeg_quality))
            p = session_dir / f"{stamp}_{idx:05d}.jpg"
            p.write_bytes(jpeg)
            self.state.last_jpeg_path = str(p)
        if self.config.save_fits:
            data, meta = self.camera.capture_raw_array()
            black = fits_black_level(meta, self.camera.profile)
            fits = write_fits(true_values(data, meta.bits), meta, black_level=black)
            (session_dir / f"{stamp}_{idx:05d}.fits").write_bytes(fits)
        self.state.frame_count += 1

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.config.interval_s + 5.0)

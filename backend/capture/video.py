"""Enregistrement vidéo — planétaire (RAW12 → SER) et général (H.264 / MJPEG).

Formats, par ordre d'importance pour l'astro :

- **RAW12 Bayer → SER** (planétaire, le format critique) : chaque frame RAW
  est écrite telle quelle dans un .ser (spec LUCAM-RECORDER), timestamps en
  trailer (SER v3), compatible AutoStakkert!3 / RegiStax / PIPP. C'est ce
  qui alimente le mode Lucky Stack en rejeu.

  Point de format soigné (vérifié sur IMX585 réel) : le flux raw unpacked
  de picamera2 livre le 12-bit **MSB-justifié** dans un conteneur 16 bits
  (valeur = sensor12 << 4, donc multiples de 16). Un SER annoncé pixel_depth
  =12 doit contenir les VRAIES valeurs 12-bit (0-4095), sinon les logiciels
  de stacking mésinterprètent la plage dynamique. On redescend donc en LSB
  (>> (16 - bits)) avant écriture. `justify_shift` rend ça explicite.

- **H.264 / MJPEG** (vidéo générale) : via les encodeurs picamera2 (matériel
  H.264 du Pi), sortie fichier directe.

Le recorder tourne dans un thread ; capture + écriture ne bloquent pas l'API.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

from backend.capture.ser import BAYER_COLOR_IDS, SerWriter

log = logging.getLogger(__name__)

# ColorID SER par pattern Bayer (convention SER, cf ser.py).
_BAYER_TO_COLOR_ID = {"RGGB": 8, "GRBG": 9, "GBRG": 10, "BGGR": 11}


class VideoRecorder:
    """Enregistre un flux caméra en SER RAW ou en vidéo encodée (H.264/MJPEG)."""

    def __init__(self, camera) -> None:
        self.camera = camera           # CameraController ouvert
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.recording = False
        self.frames_written = 0
        self.last_path: str | None = None

    # ── SER RAW (planétaire) ─────────────────────────────────────────────

    def record_ser_raw(self, path: str | Path, duration_s: float, fps: float = 0.0) -> None:
        """Lance l'enregistrement RAW12 → SER en arrière-plan.

        fps=0 → cadence capteur maximale. duration_s → durée cible.
        """
        if self.recording:
            raise RuntimeError("enregistrement déjà en cours")
        self._stop.clear()
        self.frames_written = 0
        self.recording = True
        self.last_path = str(path)
        self._thread = threading.Thread(
            target=self._ser_loop, args=(Path(path), duration_s, fps),
            daemon=True, name="video-ser")
        self._thread.start()

    def _ser_loop(self, path: Path, duration_s: float, fps: float) -> None:
        mode = self.camera.current_raw_mode
        bits = self.camera.profile.get_raw_mode(self.camera.raw_mode).format
        bits = 12 if "12" in bits else (10 if "10" in bits else 16)
        color_id = _BAYER_TO_COLOR_ID.get(mode.bayer, 8)
        # MSB-justifié 16 bits → vraies valeurs `bits`-bit
        justify_shift = max(0, 16 - bits)
        w, h = mode.delivered_size

        period = (1.0 / fps) if fps > 0 else 0.0
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with SerWriter(path, w, h, bit_depth=bits, color_id=color_id) as writer:
                t_end = time.monotonic() + duration_s
                next_t = time.monotonic()
                while not self._stop.is_set() and time.monotonic() < t_end:
                    arr, _meta = self.camera.capture_raw_array()
                    if justify_shift:
                        arr = (arr >> justify_shift).astype(np.uint16)
                    writer.add_frame(arr)
                    self.frames_written += 1
                    if period:
                        next_t += period
                        sleep = next_t - time.monotonic()
                        if sleep > 0:
                            time.sleep(sleep)
        except Exception:
            log.exception("Échec enregistrement SER RAW")
        finally:
            self.recording = False
            log.info("SER RAW terminé: %d frames → %s", self.frames_written, path)

    # ── Vidéo encodée (H.264 / MJPEG) ────────────────────────────────────

    def record_encoded(self, path: str | Path, duration_s: float, codec: str = "h264",
                        bitrate: int = 10_000_000) -> None:
        """Enregistre le flux ISP "main" en H.264 ou MJPEG via les encodeurs
        picamera2 (H.264 = encodeur matériel du Pi). Bloquant pendant
        duration_s puis arrête — lancé par l'appelant dans un thread si besoin."""
        from picamera2.encoders import H264Encoder, MJPEGEncoder
        from picamera2.outputs import FileOutput

        picam2 = self.camera._picam2
        if picam2 is None:
            raise RuntimeError("caméra non ouverte")
        if codec == "h264":
            encoder = H264Encoder(bitrate=bitrate)
        elif codec == "mjpeg":
            encoder = MJPEGEncoder(bitrate=bitrate)
        else:
            raise ValueError(f"codec inconnu: {codec!r} (h264 | mjpeg)")

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.recording = True
        self.last_path = str(path)
        try:
            picam2.start_encoder(encoder, FileOutput(str(path)))
            t_end = time.monotonic() + duration_s
            while not self._stop.is_set() and time.monotonic() < t_end:
                time.sleep(0.1)
        finally:
            try:
                picam2.stop_encoder()
            except Exception:
                pass
            self.recording = False
            log.info("Vidéo %s terminée → %s", codec, path)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)

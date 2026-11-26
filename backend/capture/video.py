"""Enregistrement vidéo — planétaire (RAW12 → SER) et général (H.264 / MJPEG).

Formats, par ordre d'importance pour l'astro :

- **RAW12 Bayer → SER** (planétaire, le format critique) : chaque image RAW
  du capteur est écrite dans un .ser (spec LUCAM-RECORDER), horodatages UTC
  du capteur en trailer (SER v3), compatible AutoStakkert!3 / RegiStax / PIPP.
  Tampon RAM + thread d'écriture (capture/ser_recorder.py) : images perdues
  comptées, 8 bits ou profondeur du capteur, ROI centré. C'est ce qui
  alimente le mode Lucky Stack en rejeu.

  Point de format soigné (vérifié sur IMX585 réel) : le flux raw unpacked
  de picamera2 livre le 12-bit **MSB-justifié** dans un conteneur 16 bits
  (valeur = sensor12 << 4, donc multiples de 16). Un SER annoncé pixel_depth
  =12 doit contenir les VRAIES valeurs 12-bit (0-4095), sinon les logiciels
  de stacking mésinterprètent la plage dynamique. On redescend donc en LSB
  (>> (16 - bits)) avant écriture (SerRecorder.shift).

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

from backend.capture.ser_recorder import SerRecorder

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
        self.ser: SerRecorder | None = None

    # ── SER RAW (planétaire) ─────────────────────────────────────────────

    def record_ser_raw(self, path: str | Path, duration_s: float, fps: float = 0.0,
                       bits: int = 0, roi: tuple[int, int] | None = None,
                       max_frames: int = 0, on_capture_end=None) -> None:
        """Lance l'enregistrement RAW → SER (tampon RAM, voir SerRecorder).

        fps=0 → toutes les images du capteur ; sinon une image au plus par
        1/fps s. bits : 0 = profondeur du capteur (vraies valeurs), 8 = octet
        de poids fort. roi : (l, h) centré, recadrage logiciel. Arrêt à
        duration_s (temps capteur) ou max_frames (0 = sans limite)."""
        if self.recording:
            raise RuntimeError("enregistrement déjà en cours")
        self._stop.clear()
        self.frames_written = 0
        self.last_path = str(path)
        self.ser = SerRecorder(self.camera, Path(path), bits=bits, roi=roi, fps=fps,
                               max_frames=max_frames, max_seconds=duration_s,
                               on_done=self._ser_done, on_capture_end=on_capture_end)
        self.recording = True

    def _ser_done(self, rec: "SerRecorder") -> None:
        self.frames_written = rec.written
        self.recording = False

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
        """Arrête la capture ; un SER finit de vider son tampon en arrière-plan
        (`recording` reste vrai jusque-là)."""
        self._stop.set()
        if self.ser is not None:
            self.ser.request_stop("arrêt demandé")
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def status(self) -> dict | None:
        if self.ser is not None:
            st = self.ser.status()
            self.frames_written = st["written"]
            return st
        return None

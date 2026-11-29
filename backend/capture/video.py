"""Enregistrement vidéo — planétaire (RAW12 → SER) et général (MP4 H.264).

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

- **MP4 H.264** (vidéo à regarder ou partager, pas pour l'empilement) :
  flux ISP "main" encodé par picamera2, en LOGICIEL sur Pi 5 (libav, pas
  d'encodeur matériel), dans un conteneur MP4 avec l'horodatage de chaque
  image (PyavOutput). L'ancien .h264 nu sans conteneur annonçait 30 i/s
  quelle que soit la cadence réelle et n'était pas lu par tous les
  lecteurs ; MJPEG retiré (fichiers lourds, sans intérêt à côté du MP4).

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


def _stamp_main(request) -> None:
    """pre_callback picamera2 : incruste l'heure de prise (SensorTimestamp)
    dans le flux main, avant l'encodeur H.264."""
    from picamera2 import MappedArray

    from backend.capture.ser import sensor_unix
    from backend.processing.timestamp import draw_timestamp
    try:
        ts = sensor_unix(request.get_metadata().get("SensorTimestamp", 0))
        with MappedArray(request, "main") as m:
            draw_timestamp(m.array, ts)
    except Exception:
        log.exception("Incrustation de l'heure")


class VideoRecorder:
    """Enregistre un flux caméra en SER RAW ou en vidéo MP4 (H.264)."""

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

    # ── Vidéo MP4 (H.264) ────────────────────────────────────────────────

    def record_mp4(self, path: str | Path, duration_s: float, bitrate: int = 10_000_000,
                   on_end=None, timestamp: bool = True) -> None:
        """Enregistre le flux ISP "main" en MP4 H.264 (encodeur logiciel libav
        sur Pi 5, horodatages réels de chaque image). Bloquant pendant
        duration_s ou jusqu'à stop() — lancé par l'appelant dans un thread.
        on_end : appelé à la fin, encodeur arrêté (rétablir la taille du flux).
        timestamp : date/heure de prise incrustées dans chaque image, par un
        pre_callback sur le flux main (donc visibles aussi dans l'aperçu le
        temps de la vidéo ; le RAW n'est pas touché)."""
        from picamera2.encoders import H264Encoder
        from picamera2.outputs import PyavOutput

        picam2 = self.camera._picam2
        try:
            if picam2 is None:
                raise RuntimeError("caméra non ouverte")
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.recording = True
            self.last_path = str(path)
            self.frames_written = 0
            if timestamp:
                picam2.pre_callback = _stamp_main
            encoder = H264Encoder(bitrate=bitrate)
            picam2.start_encoder(encoder, PyavOutput(str(path), format="mp4"))
            t0 = time.monotonic()
            t_end = t0 + duration_s
            while not self._stop.is_set() and time.monotonic() < t_end:
                time.sleep(0.1)
            try:
                picam2.stop_encoder()
            except Exception:
                log.exception("Arrêt de l'encodeur")
            log.info("Vidéo MP4 terminée → %s (%.1f s)", path, time.monotonic() - t0)
        except Exception:
            log.exception("Vidéo MP4")
        finally:
            if picam2 is not None and picam2.pre_callback is _stamp_main:
                picam2.pre_callback = None
            self.recording = False
            if on_end is not None:
                try:
                    on_end()
                except Exception:
                    log.exception("Fin de vidéo MP4")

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

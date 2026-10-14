"""Wrapper générique picamera2, piloté par un SensorProfile.

Une seule classe pour tous les capteurs : la différence entre IMX585 et
IMX327 n'est que de la donnée (voir sensors.py), pas du code. open() ne
lève jamais côté serveur HTTP — un échec capteur (mauvais capteur branché,
driver absent, erreur d'allocation CMA transitoire) ne doit pas empêcher
l'API de démarrer : l'UI doit rester joignable pour diagnostiquer/changer
de capteur.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from backend.camera.sensors import RawMode, SensorProfile, bits_from_format, get_sensor_profile

log = logging.getLogger(__name__)


@dataclass
class FrameMeta:
    """Métadonnées d'une frame RAW brute, calquées sur les en-têtes
    X-* attendues par m8s-ctrl pour /guide/frame (voir routes_guide.py)."""
    width: int
    height: int
    stride: int
    bits: int
    bayer: str
    raw_mode: str
    binned: bool
    sensor: str
    exposure_us: int
    gain: float
    sensor_timestamp_ns: int
    wall_time: float


class CameraController:
    def __init__(self, sensor_name: str, raw_mode_name: str | None = None) -> None:
        self.profile: SensorProfile = get_sensor_profile(sensor_name)
        self.raw_mode: str = raw_mode_name or self.profile.raw_modes[0].name
        self._picam2 = None

    @property
    def current_raw_mode(self) -> RawMode:
        return self.profile.get_raw_mode(self.raw_mode)

    def open(self) -> None:
        from picamera2 import Picamera2  # import tardif : absent/cassé hors Pi

        mode = self.current_raw_mode
        picam2 = Picamera2()
        config = picam2.create_video_configuration(
            raw={"size": mode.size, "format": mode.format},
            main={"size": mode.delivered_size},
        )
        picam2.configure(config)
        picam2.start()
        self._picam2 = picam2
        log.info("Caméra ouverte: %s / mode %s (%s)", self.profile.name, mode.name, mode.size)

    def reset_mode_to_default(self) -> None:
        self.raw_mode = self.profile.raw_modes[0].name

    def set_gain(self, gain: float) -> None:
        if self._picam2 is not None:
            self._picam2.set_controls({"AnalogueGain": gain})

    def set_exposure_us(self, exposure_us: int) -> None:
        if self._picam2 is not None:
            self._picam2.set_controls({"ExposureTime": exposure_us})

    def capture_raw_packed(self) -> tuple[bytes, FrameMeta]:
        """Capture une frame RAW empaquetée, sans dépaquetage ni traitement
        — contrat /guide/frame : le Pi ne fait jamais de travail CPU
        optionnel pendant le guidage (dépaquetage fait côté M8S)."""
        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        mode = self.current_raw_mode
        request = self._picam2.capture_request()
        try:
            buf = request.make_buffer("raw")
            md = request.get_metadata()
        finally:
            request.release()
        meta = FrameMeta(
            width=mode.delivered_size[0],
            height=mode.delivered_size[1],
            stride=buf.strides[0] if hasattr(buf, "strides") else mode.size[0],
            bits=bits_from_format(mode.format),
            bayer=mode.bayer,
            raw_mode=mode.name,
            binned=mode.binned,
            sensor=self.profile.name,
            exposure_us=int(md.get("ExposureTime", 0)),
            gain=float(md.get("AnalogueGain", 0.0)),
            sensor_timestamp_ns=int(md.get("SensorTimestamp", 0)),
            wall_time=time.time(),
        )
        return bytes(buf), meta

    def close(self) -> None:
        if self._picam2 is not None:
            self._picam2.close()
            self._picam2 = None

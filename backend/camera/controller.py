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
import threading
import time
from dataclasses import dataclass

from backend.camera import sensor_ctrl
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
    def __init__(self, sensor_name: str, raw_mode_name: str | None = None,
                 gain: float = 1.0, exposure_us: int = 100_000) -> None:
        self.profile: SensorProfile = get_sensor_profile(sensor_name)
        self.raw_mode: str = raw_mode_name or self.profile.raw_modes[0].name
        self._picam2 = None
        self._raw_stride: int | None = None
        # Réglages courants, gardés ici pour les rapporter (statut /ws/control
        # des pages Multicam) et les réappliquer après un changement de mode.
        self.gain: float = gain
        self.exposure_us: int = int(exposure_us)
        self.wb_red: float = 1.0
        self.wb_blue: float = 1.0
        # Décalage de la fenêtre des modes crop depuis le centre de la
        # matrice (px natifs) — gardé d'un mode crop à l'autre.
        self.crop_offset: tuple[int, int] = (0, 0)
        self._lock = threading.Lock()
        # Appelées par picamera2 (son thread caméra) pour chaque image
        # produite — présélection du flux /ws/raw (voir add_frame_callback).
        self._frame_callbacks: list = []

    # ── Propriétés attendues par le flux /ws/raw (contrat Multicam) ──────
    @property
    def sensor(self) -> str:
        return self.profile.name

    @property
    def raw_bits(self) -> int:
        return bits_from_format(self.current_raw_mode.format)

    @property
    def raw_size(self) -> tuple[int, int]:
        return self.current_raw_mode.delivered_size

    @property
    def bayer_pattern(self) -> str:
        return self.current_raw_mode.bayer

    @property
    def current_raw_mode(self) -> RawMode:
        return self.profile.get_raw_mode(self.raw_mode)

    def open(self) -> None:
        from backend.camera.libcamera_env import use_custom_libcamera

        use_custom_libcamera()
        from picamera2 import Picamera2  # import tardif : absent/cassé hors Pi

        picam2 = Picamera2()
        self._write_crop_offset()   # le driver garde l'ancienne valeur sinon
        self._configure(picam2)
        picam2.post_callback = self._dispatch_frame
        picam2.start()
        self._picam2 = picam2
        self._apply_controls()
        mode = self.current_raw_mode
        log.info("Caméra ouverte: %s / mode %s (%s)", self.profile.name, mode.name, mode.size)

    def _configure(self, picam2) -> None:
        mode = self.current_raw_mode
        config = picam2.create_video_configuration(
            # unpacked=True : sur Pi 5, le pipeline PiSP/CFE livre par défaut
            # le flux "raw" en RGGB_PISP_COMP1 (companding compressé avec
            # perte), même en demandant explicitement un format *_CSI2P —
            # unpacked force un vrai flux linéaire non compressé (SRGGB16,
            # 16 bits/pixel conteneur pour une précision réelle de
            # mode.format, ex. 12 bits). Vérifié empiriquement sur IMX585 :
            # sans ce flag, stride/framesize correspondent à du compressé,
            # pas aux bits/pixel attendus.
            raw={"size": mode.size, "format": "SRGGB" + str(bits_from_format(mode.format)), "unpacked": True},
            main={"size": mode.delivered_size},
        )
        picam2.configure(config)
        self._raw_stride = picam2.camera_configuration()["raw"]["stride"]

    def _apply_controls(self) -> None:
        if self._picam2 is not None:
            self._picam2.set_controls({"AnalogueGain": self.gain, "ExposureTime": self.exposure_us,
                                       "FrameDurationLimits": self._frame_duration(),
                                       "ColourGains": (self.wb_red, self.wb_blue)})

    def _frame_duration(self) -> tuple[int, int]:
        """Durée de trame = pose (comme Multicam) : sans cela libcamera garde
        sa durée par défaut (~30 i/s) même en pose courte ; le plancher réel
        est celui du mode capteur, imposé par le driver."""
        return (self.exposure_us, self.exposure_us)

    def set_mode(self, name: str) -> None:
        """Change de mode capteur à chaud (stop → reconfigure → start), en
        gardant gain/pose/balance."""
        mode = self.profile.get_raw_mode(name)   # ValueError si inconnu
        with self._lock:
            self.raw_mode = name
            if mode.sensor_crop and self.profile.crop_ctrl_ids is not None:
                # même centre, ramené dans la matrice pour cette taille de fenêtre
                self.crop_offset = self._clamp_crop(mode, *self.crop_offset)
                self._write_crop_offset()
            if self._picam2 is not None:
                self._picam2.stop()
                self._configure(self._picam2)
                self._picam2.start()
                self._apply_controls()
        log.info("Mode capteur → %s", name)

    def _clamp_crop(self, mode: RawMode, x: int, y: int) -> tuple[int, int]:
        sw, sh = self.profile.raw_size
        mx, my = (sw - mode.size[0]) // 2, (sh - mode.size[1]) // 2
        return (max(-mx, min(mx, int(x))), max(-my, min(my, int(y))))

    def _write_crop_offset(self) -> None:
        ids = self.profile.crop_ctrl_ids
        if ids is None:
            return
        dev = sensor_ctrl.find_subdev(self.profile.name)
        if dev is None:
            log.warning("Subdev %s introuvable : position du crop non appliquée", self.profile.name)
            return
        for cid, v in zip(ids, self.crop_offset):
            sensor_ctrl.set_ctrl(dev, cid, v)

    def set_crop(self, x: int, y: int, mode_name: str | None = None) -> None:
        """Place la fenêtre crop (décalage depuis le centre, px natifs) et
        passe au besoin dans le mode crop `mode_name`. Le flux est relancé
        pour que le driver la reprenne au démarrage, comme pour set_mode."""
        if self.profile.crop_ctrl_ids is None:
            raise ValueError(f"{self.profile.name} : pas de crop déplaçable")
        mode = self.profile.get_raw_mode(mode_name or self.raw_mode)
        if not mode.sensor_crop:
            raise ValueError(f"{mode.name} n'est pas un mode crop")
        with self._lock:
            self.crop_offset = self._clamp_crop(mode, x, y)
            self.raw_mode = mode.name
            self._write_crop_offset()
            if self._picam2 is not None:
                self._picam2.stop()
                self._configure(self._picam2)
                self._picam2.start()
                self._apply_controls()
        log.info("Crop %s, décalage %s", mode.name, self.crop_offset)

    def set_wb(self, red: float, blue: float) -> None:
        """Gains couleur de l'ISP (flux "main" seulement, le RAW n'en dépend pas)."""
        self.wb_red = max(0.1, min(8.0, red))
        self.wb_blue = max(0.1, min(8.0, blue))
        if self._picam2 is not None:
            self._picam2.set_controls({"ColourGains": (self.wb_red, self.wb_blue)})

    def _dispatch_frame(self, request) -> None:
        for fn in list(self._frame_callbacks):
            try:
                fn(request)
            except Exception:
                log.exception("Callback d'image en échec")

    def add_frame_callback(self, fn) -> None:
        """`fn(request)` est appelée dans le thread caméra pour chaque image
        produite, y compris celles qu'aucune capture ne demande. Elle doit
        rendre la main vite (request.acquire() pour garder l'image)."""
        self._frame_callbacks.append(fn)

    def remove_frame_callback(self, fn) -> None:
        if fn in self._frame_callbacks:
            self._frame_callbacks.remove(fn)

    def reset_mode_to_default(self) -> None:
        self.raw_mode = self.profile.raw_modes[0].name

    def set_gain(self, gain: float) -> None:
        self.gain = max(1.0, min(self.profile.gain_max, float(gain)))
        if self._picam2 is not None:
            self._picam2.set_controls({"AnalogueGain": self.gain})

    def set_exposure_us(self, exposure_us: int) -> None:
        self.exposure_us = max(1, int(exposure_us))
        if self._picam2 is not None:
            self._picam2.set_controls({"ExposureTime": self.exposure_us,
                                       "FrameDurationLimits": self._frame_duration()})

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
            stride=self._raw_stride,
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

    def capture_raw_array(self):
        """Frame RAW en array numpy uint16 (height, width), valeurs linéaires
        sur `mode.format` bits. Simple par rapport à l'équivalent Multicam
        (_unpack_raw12/_unpack_raw10 en bit-packing manuel) parce que notre
        flux raw est déjà configuré `unpacked=True` (voir open()) — chaque
        pixel est déjà un uint16 entier, il n'y a que le padding de stride à
        retirer, pas de bits à extraire d'un empaquetage 12/10 bits sur 3/5
        octets."""
        import numpy as np

        payload, meta = self.capture_raw_packed()
        row_words = meta.stride // 2
        array = np.frombuffer(payload, dtype="<u2").reshape(-1, row_words)
        return array[: meta.height, : meta.width], meta

    def capture_raw_u16(self):
        """(RAW uint16 justifié MSB (h, w), métadonnées libcamera) — le flux
        est déjà dépaqueté par le PiSP (unpacked=True) : contrairement à
        Multicam sur Pi Zero, aucun dépaquetage logiciel."""
        import numpy as np

        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        mode = self.current_raw_mode
        request = self._picam2.capture_request()
        try:
            buf = request.make_buffer("raw")
            md = request.get_metadata()
        finally:
            request.release()
        rows = np.frombuffer(buf, dtype="<u2").reshape(-1, self._raw_stride // 2)
        w, h = mode.delivered_size
        return rows[:h, :w], md

    def capture_frame(self):
        """Image ISP "main" en BGR uint8 (h, w, 3)."""
        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        array = self._picam2.capture_array("main")
        # XBGR8888 = octets [R, G, B, X] en mémoire (mesuré : gain rouge de
        # l'ISP → canal 0) ; inversé pour obtenir du BGR (OpenCV).
        return array[:, :, :3][:, :, ::-1].copy()

    def status(self) -> dict:
        """Statut au format de Multicam (pages Live/Lucky Stack)."""
        return {
            "sensor": self.sensor, "gain": self.gain, "gain_max": self.profile.gain_max,
            "exposure_us": self.exposure_us, "exposure_ms": self.exposure_us / 1000,
            "raw_mode": self.raw_mode, "raw_modes": [m.name for m in self.profile.raw_modes],
            "raw_modes_info": [
                {"name": m.name, "width": m.delivered_size[0], "height": m.delivered_size[1],
                 "binned": m.binned, "bits": bits_from_format(m.format), "sensor_crop": m.sensor_crop}
                for m in self.profile.raw_modes],
            "raw_size": list(self.raw_size), "wb_red": self.wb_red, "wb_blue": self.wb_blue,
            "sensor_size": list(self.profile.raw_size), "crop_offset": list(self.crop_offset),
            "crop_movable": self.profile.crop_ctrl_ids is not None,
            "open": self._picam2 is not None,
        }

    def capture_preview_jpeg(self, quality: int = 80) -> bytes:
        """Snapshot JPEG du flux ISP "main" — utilisé par la preview live
        de l'UI, jamais par le chemin /guide/frame (raw, non traité).
        Encodage OpenCV : 18 ms contre 75 ms pour PIL en 1928×1090 (mesuré),
        soit ~20 % d'un cœur au lieu de ~75 % à 10 i/s."""
        import cv2

        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        array = self._picam2.capture_array("main")
        # XBGR8888 = [R, G, B, X] en mémoire (mesuré) → BGR pour OpenCV.
        bgr = cv2.cvtColor(array, cv2.COLOR_RGBA2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
        if not ok:
            raise RuntimeError("encodage JPEG de la preview en échec")
        return buf.tobytes()

    def close(self) -> None:
        if self._picam2 is not None:
            self._picam2.close()
            self._picam2 = None

"""Enregistrement SER à tampon RAM (repris de Multicam-A7S, api/routes_ser.py).

Chaque image produite par la caméra arrive par la fonction de rappel du
contrôleur (thread caméra de picamera2, aucune image ratée par une boucle de
capture trop lente) ; elle est recadrée (ROI centré, facultatif), ramenée aux
vraies valeurs (profondeur du capteur, ou 8 bits = octet de poids fort) et
copiée dans un tampon circulaire en RAM. Un thread d'écriture vide ce tampon
sur le disque.

Si le disque n'écrit pas assez vite, le tampon se remplit ; plein, les images
suivantes sont perdues (compteur `dropped`) jusqu'à ce qu'il se libère.
L'enregistrement continue au débit du disque ; les horodatages du fichier
(capteur, UTC) gardent la trace des trous.

Format : vraies valeurs à la profondeur annoncée dans l'en-tête (12 bits :
0-4095), comme le reste de Rpicamera3 (voir video.py et la note de format) ;
horodatages en pas de 100 ns depuis l'an 1 (ser.ticks).
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import numpy as np

from backend.camera.sensors import bits_from_format
from backend.capture.ser import HEADER_SIZE, build_header, ticks

log = logging.getLogger(__name__)

_COLOR_ID = {"RGGB": 8, "GRBG": 9, "GBRG": 10, "BGGR": 11}
_RAM_RESERVE = 900 << 20     # laissés au système, au service et à l'aperçu
_RAM_MAX = 2 << 30
_DISK_MARGIN = 1 << 30       # jamais remplir le disque complètement
_SYNC_BYTES = 64 << 20       # fdatasync + abandon du cache de page


def _mem_available() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    return 0


def _center_box(w_full: int, h_full: int, roi: tuple[int, int] | None) -> tuple[int, int, int, int]:
    """(x0, y0, l, h) du ROI centré, tailles et décalages pairs (phase Bayer gardée)."""
    if not roi:
        return 0, 0, w_full, h_full
    w = min(int(roi[0]), w_full) & ~1
    h = min(int(roi[1]), h_full) & ~1
    return ((w_full - w) // 2) & ~1, ((h_full - h) // 2) & ~1, w, h


def geometry(camera, bits: int, roi: tuple[int, int] | None) -> dict[str, Any]:
    mode = camera.current_raw_mode
    raw_bits = bits_from_format(mode.format)
    out_bits = 8 if bits == 8 else raw_bits
    dw, dh = mode.delivered_size
    x0, y0, w, h = _center_box(dw, dh, roi)
    x0 += (mode.size[0] - dw) // 2          # modes à crop_width : RAW non recadré
    itemsize = 1 if out_bits == 8 else 2
    return {"mode": mode, "raw_bits": raw_bits, "bits": out_bits, "box": (x0, y0, w, h),
            "w": w, "h": h, "frame_bytes": w * h * itemsize,
            "dtype": np.uint8 if out_bits == 8 else np.uint16}


def ram_slots(frame_bytes: int) -> int:
    return int(max(0, min(_RAM_MAX, _mem_available() - _RAM_RESERVE)) // frame_bytes)


class SerRecorder:
    def __init__(self, camera, path: Path, bits: int = 0, roi: tuple[int, int] | None = None,
                 fps: float = 0.0, max_frames: int = 0, max_seconds: float = 0.0,
                 on_done: Callable[["SerRecorder"], None] | None = None,
                 on_capture_end: Callable[[], None] | None = None) -> None:
        self.camera = camera
        g = geometry(camera, bits, roi)
        self.mode, self.box, self.bits = g["mode"], g["box"], g["bits"]
        self.w, self.h, self.frame_bytes = g["w"], g["h"], g["frame_bytes"]
        # Le flux RAW est justifié MSB sur 16 bits : décalage vers les vraies valeurs
        self.shift = 16 - self.bits
        self.period_ns = int(1e9 / fps) if fps > 0 else 0
        self.max_seconds = max_seconds
        self.on_done = on_done
        self.on_capture_end = on_capture_end
        path.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(path.parent).free - _DISK_MARGIN
        disk_frames = max(0, free // (self.frame_bytes + 8))
        self.max_frames = int(min(max_frames or disk_frames, disk_frames))
        if self.max_frames < 1:
            raise RuntimeError("disque plein")
        nslots = min(ram_slots(self.frame_bytes), self.max_frames)
        if nslots < 8:
            raise RuntimeError("RAM libre insuffisante pour le tampon")
        # np.empty : pages réservées seulement quand on y écrit
        self.ring = np.empty((nslots, self.h, self.w), dtype=g["dtype"])
        self.nslots = nslots
        self.free: deque[int] = deque(range(nslots))
        self.ready: deque[tuple[int, int]] = deque()
        self.cond = threading.Condition()
        self.stamps: list[int] = []
        self.captured = self.written = self.dropped = self.skipped = 0
        self.max_used = 0
        self.missed = 0           # trames du capteur jamais reçues (d'après les horodatages)
        self._prev_ts = 0
        self.copy_s = 0.0
        self.state = "recording"
        self.stop_reason: str | None = None
        self.error: str | None = None
        self._stopping = False
        # SensorTimestamp (CLOCK_MONOTONIC) → temps Unix
        self._clock = time.time() - time.monotonic()
        self.t_start = time.monotonic()
        self.ts_first: int | None = None      # horodatage capteur (ns)
        self.ts_last: int | None = None
        self._next_ns = 0
        self.t_end: float | None = None
        self.write_seconds = 0.0
        self.path = path
        self.filename = path.name
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        self.start_unix = time.time()
        self.color_id = _COLOR_ID.get(self.mode.bayer, 8)
        os.write(self.fd, self._header(0))
        from picamera2 import MappedArray      # import tardif : absent hors Pi
        self._mapped_cls = MappedArray
        self._writer = threading.Thread(target=self._write_loop, name="ser-writer", daemon=True)
        self._writer.start()
        camera.add_frame_callback(self._on_frame)
        log.warning("[ser] %s : %dx%d, %d bits, tampon %d images (%.0f Mo), max %d images / %s s",
                    self.filename, self.w, self.h, self.bits, nslots, nslots * self.frame_bytes / 1e6,
                    self.max_frames, max_seconds or "∞")

    def _header(self, frames: int) -> bytes:
        return build_header(self.w, self.h, self.bits, self.color_id, frames, self.start_unix,
                            instrument=f"{self.camera.sensor.upper()} Rpicamera3")

    # --- thread caméra ----------------------------------------------------
    def _on_frame(self, request) -> None:
        if self._stopping:
            return
        if tuple(request.config["raw"]["size"]) != tuple(self.mode.size):
            self.request_stop("mode capteur changé")
            return
        md = request.get_metadata()
        ts = int(md.get("SensorTimestamp", 0)) or time.monotonic_ns()
        # Trames que le capteur a produites sans qu'elles nous parviennent
        # (thread caméra en retard, tampons libcamera épuisés)
        fd_ns = int(md.get("FrameDuration", 0)) * 1000
        if self._prev_ts and fd_ns:
            self.missed += max(0, round((ts - self._prev_ts) / fd_ns) - 1)
        self._prev_ts = ts
        if self.period_ns:
            if self._next_ns and ts < self._next_ns - 1_000_000:   # 1 ms de tolérance (gigue)
                self.skipped += 1
                return
            # pas fixe tant qu'on suit ; repart de cette image après un trou
            nxt = self._next_ns + self.period_ns if self._next_ns else 0
            self._next_ns = nxt if nxt > ts else ts + self.period_ns
        with self.cond:
            if not self.free:
                self.dropped += 1
                return
            k = self.free.popleft()
        x0, y0, w, h = self.box
        t0 = time.perf_counter()
        with self._mapped_cls(request, "raw") as m:
            src = m.array.view(np.uint16)[y0:y0 + h, x0:x0 + w]
            np.right_shift(src, self.shift, out=self.ring[k], casting="unsafe")
        self.copy_s += time.perf_counter() - t0
        with self.cond:
            self.ready.append((k, ticks(ts / 1e9 + self._clock)))
            self.captured += 1
            self.max_used = max(self.max_used, self.nslots - len(self.free))
            self.cond.notify()
        if self.ts_first is None:
            self.ts_first = ts
        self.ts_last = ts
        if self.captured >= self.max_frames:
            self.request_stop("nombre d'images atteint")
        elif self.max_seconds and (ts - self.ts_first) / 1e9 >= self.max_seconds:
            self.request_stop("durée atteinte")

    def request_stop(self, reason: str) -> None:
        if self._stopping:
            return
        self._stopping = True
        self.stop_reason = reason
        self.camera.remove_frame_callback(self._on_frame)
        self._capture_ended()
        with self.cond:
            if self.state == "recording":
                self.state = "flushing"
            self.cond.notify()
        log.warning("[ser] arrêt : %s (%d images, %d perdues)", reason, self.captured, self.dropped)

    def _capture_ended(self) -> None:
        cb, self.on_capture_end = self.on_capture_end, None
        if cb is not None:
            try:
                cb()
            except Exception:
                log.exception("[ser] fin de capture : rappel en échec")

    # --- thread d'écriture ------------------------------------------------
    def _write_loop(self) -> None:
        unsynced = 0
        synced_to = HEADER_SIZE
        try:
            while True:
                with self.cond:
                    while not self.ready and not self._stopping:
                        self.cond.wait(1.0)
                    if not self.ready:
                        break
                    k, stamp = self.ready.popleft()
                t = time.monotonic()
                mv = memoryview(self.ring[k]).cast("B")
                while mv:
                    mv = mv[os.write(self.fd, mv):]
                unsynced += self.frame_bytes
                if unsynced >= _SYNC_BYTES:
                    # sans cela le cache de page grossit et concurrence le tampon
                    os.fdatasync(self.fd)
                    os.posix_fadvise(self.fd, synced_to, unsynced, os.POSIX_FADV_DONTNEED)
                    synced_to += unsynced
                    unsynced = 0
                self.write_seconds += time.monotonic() - t
                self.stamps.append(stamp)
                self.written += 1
                with self.cond:
                    self.free.append(k)
            os.write(self.fd, np.asarray(self.stamps, dtype="<i8").tobytes())
            os.pwrite(self.fd, self._header(self.written), 0)
            os.fsync(self.fd)
            self.state = "done"
        except Exception as e:
            log.exception("[ser] écriture en échec")
            self.error = str(e)
            self.state = "error"
            self._stopping = True
            self.camera.remove_frame_callback(self._on_frame)
            self._capture_ended()
        finally:
            os.close(self.fd)
            self.ring = None
            self.t_end = time.monotonic()
            log.warning("[ser] %s : %d images écrites (%.0f Mo/s), %d perdues", self.filename,
                        self.written, self.written * self.frame_bytes / max(self.write_seconds, 1e-3) / 1e6,
                        self.dropped)
            if self.on_done is not None:
                self.on_done(self)

    def status(self) -> dict[str, Any]:
        now = self.t_end or time.monotonic()
        dur = (self.ts_last - self.ts_first) / 1e9 if self.ts_first is not None and self.ts_last else 0.0
        used = self.nslots - len(self.free) if self.ring is not None else 0
        return {
            "state": self.state, "filename": self.filename, "bits": self.bits,
            "width": self.w, "height": self.h,
            "captured": self.captured, "written": self.written, "dropped": self.dropped,
            "skipped": self.skipped, "missed": self.missed,
            "copy_ms": round(self.copy_s / self.captured * 1e3, 2) if self.captured else None,
            "fps": round((self.captured - 1) / dur, 1) if dur > 0 else None,
            "elapsed_s": round(now - self.t_start, 1),
            "buffer_frames": self.nslots, "buffer_used": used, "buffer_max_used": self.max_used,
            "write_mbps": round(self.written * self.frame_bytes / self.write_seconds / 1e6, 1)
                          if self.write_seconds > 0 else None,
            "size_mb": round((HEADER_SIZE + self.written * self.frame_bytes) / 1e6, 1),
            "stop_reason": self.stop_reason, "error": self.error,
        }


def estimate(camera, path_dir: Path, bits: int = 0, roi: tuple[int, int] | None = None) -> dict[str, Any]:
    """Taille d'image, débit entrant, tampon possible (pour l'interface)."""
    g = geometry(camera, bits, roi)
    exp = max(1, int(getattr(camera, "exposure_us", 0)))
    fmax = camera.frame_rate_max(g["mode"]) if hasattr(camera, "frame_rate_max") else None
    fps = min(1e6 / exp, fmax) if fmax else 1e6 / exp
    path_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path_dir).free - _DISK_MARGIN
    slots = ram_slots(g["frame_bytes"])
    return {"width": g["w"], "height": g["h"], "bits": g["bits"], "fps": round(fps, 1),
            "in_mbps": round(fps * g["frame_bytes"] / 1e6, 1),
            "buffer_frames": slots, "buffer_s": round(slots / fps, 1) if fps else None,
            "disk_frames": int(max(0, free) // (g["frame_bytes"] + 8))}


"""Flux RAW /ws/raw au protocole Multicam — porté de Multicam
(api/routes_raw_stream.py), consommé tel quel par ses pages Live/Lucky Stack.

Trame binaire : [uint32 BE longueur JSON][JSON métadonnées][charge utile].
Commandes client (JSON) : credit, set_rate, set_roi, set_bitdepth,
set_format, set_preselect, set_compression, stop. Contrôle de flux par
crédits, présélection par netteté sur le Pi, compression zstd : logique
reprise à l'identique.

Ce qui change sur le Pi 5 : le flux RAW sort déjà dépaqueté du PiSP en
uint16 justifié MSB (CameraController, unpacked=True) — exactement le
format 16 bits que Multicam produisait après dépaquetage logiciel. Le
16 bits n'est donc qu'un recadrage, le 8 bits un décalage de 8 bits ;
raw_msb8/unpack_raw_box (indispensables sur Pi Zero) disparaissent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel

from backend.api.routes_preview import pause_preview, resume_preview
from backend.multicam import zstd

log = logging.getLogger(__name__)
router = APIRouter()

_DEFAULT_FPS = 5
_MAX_FPS = 120
_JPEG_QUALITY = 90

_capture_lock = asyncio.Lock()
# Captures d'avance d'un client parti : référencées jusqu'à leur fin.
_orphans: set[asyncio.Task] = set()


def _discard_orphan(task: asyncio.Task) -> None:
    _orphans.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.info("[ws/raw] capture d'avance abandonnée : %s", task.exception())


def _center_box(w_full: int, h_full: int, roi: tuple[int, int] | None) -> tuple[int, int, int, int]:
    """(x0, y0, w, h) du ROI centré — décalages pairs : phase Bayer conservée."""
    if roi is None:
        return 0, 0, w_full, h_full
    roi_w = min(roi[0], w_full)
    roi_h = min(roi[1], h_full)
    x0 = ((w_full - roi_w) // 2) & ~1
    y0 = ((h_full - roi_h) // 2) & ~1
    return x0, y0, roi_w, roi_h


def _center_crop(arr, roi: tuple[int, int] | None):
    x0, y0, w, h = _center_box(arr.shape[1], arr.shape[0], roi)
    return arr[y0:y0 + h, x0:x0 + w]


def _black_level(meta, camera=None) -> float | None:
    """Niveau de noir (échelle 16 bits) : libcamera, sinon profil capteur."""
    levels = (meta or {}).get("SensorBlackLevels")
    if levels:
        return sum(levels) / len(levels)
    fallback = getattr(getattr(camera, "profile", None), "black_level", 0)
    return float(fallback) if fallback else None


class Preselector:
    """Présélection Lucky Stack sur le Pi (reprise de Multicam) : seules les
    images les plus nettes (fraction `keep`) sont envoyées. Seuil =
    percentile (1 - keep) des 50 derniers scores ; 5 premières acceptées."""
    WINDOW = 50

    def __init__(self, keep: float) -> None:
        self.keep = keep
        self.scores: deque[float] = deque(maxlen=self.WINDOW)
        self.analyzed = 0
        self.sent = 0
        self.skipped = 0
        self.max_tries = max(2, math.ceil(3 / keep))
        self._lock = threading.Lock()

    def accepts(self, score: float) -> bool:
        with self._lock:
            self.analyzed += 1
            self.scores.append(score)
            if len(self.scores) < 5:
                return True
            ranked = sorted(self.scores)
            idx = max(0, math.floor((1 - self.keep) * len(ranked)) - 1)
            return score >= ranked[idx]


def _sharpness(plane: np.ndarray) -> float:
    """Netteté passe-bande (identique à Multicam / cpu_analyze_worker.js) :
    pyrDown puis Laplacien, écart-type sur le disque (> 30 % du max) divisé
    par sa luminosité moyenne ; tout le plan si le disque est trop petit."""
    b = cv2.pyrDown(np.asarray(plane, dtype=np.float32))
    lap = cv2.Laplacian(b, cv2.CV_32F, ksize=1)
    peak = float(b.max())
    mask = cv2.compare(b, 0.3 * peak, cv2.CMP_GT) if peak > 0 else None
    if mask is None or cv2.countNonZero(mask) < 64:
        mask = None
    mean = float(cv2.mean(b, mask=mask)[0])
    if mean <= 0:
        return 0.0
    return float(cv2.meanStdDev(lap, mask=mask)[1][0, 0]) / mean


def _green_msb8(raw: np.ndarray, box: tuple[int, int, int, int], bayer: str) -> np.ndarray:
    """Un plan vert de la boîte du ROI (demi-résolution, une couleur), sur
    les 8 bits de poids fort du RAW uint16 justifié MSB."""
    x0, y0, w, h = box
    gx = 0 if bayer[0] == "G" else 1
    return (raw[y0:y0 + h:2, x0 + gx:x0 + w:2] >> 8).astype(np.uint8)


def _select(capture, score, presel: Preselector | None):
    """Capture jusqu'à une image retenue par `presel`. → (image, score, essais)."""
    if presel is None:
        return capture(), None, 1
    best = None
    for tries in range(1, presel.max_tries + 1):
        item = capture()
        s = score(item)
        if presel.accepts(s):
            presel.sent += 1
            return item, s, tries
        if best is None or s > best[1]:
            best = (item, s)
    presel.sent += 1
    return best[0], best[1], presel.max_tries


def _extract_raw(raw: np.ndarray, box: tuple[int, int, int, int], bit_depth: int) -> np.ndarray:
    """Boîte du ROI en 8 bits (poids fort) ou 16 bits justifié MSB (copie)."""
    x0, y0, w, h = box
    sub = raw[y0:y0 + h, x0:x0 + w]
    if bit_depth == 8:
        return (sub >> 8).astype(np.uint8)
    return np.ascontiguousarray(sub)


def _encode_raw(data: np.ndarray, compression: str, timing: dict) -> bytes:
    t_tobytes = time.monotonic()
    payload = data.tobytes()
    t_compress = time.monotonic()
    if compression == "zstd":
        payload = zstd.compress(payload)
    t_done = time.monotonic()
    timing.update({
        "tobytes_ms": (t_compress - t_tobytes) * 1000,
        "compress_ms": (t_done - t_compress) * 1000,
        "payload_bytes": len(payload),
    })
    return payload


# ── Suivi de la planète par la fenêtre capteur (page Lucky Multicam) ─────
# Même suivi que la vue Lucky de Rpicamera3 (crop_tracker.py), fait ici sur
# l'image capteur entière avant envoi : la page recentre déjà chaque image
# sur son barycentre (cible Planète), le déplacement lui est transparent.
# Les images prises pendant un déplacement ne sont pas envoyées. Activé par
# la case « Suivre la planète » injectée dans la page Lucky
# (mc_sensor_zone.js) ; la page Live Stack le coupe à son chargement.
_tracker = None


_track_pool = ThreadPoolExecutor(1, thread_name_prefix="mc-track")


class _TrackFeed:
    """Mesure sur le flux caméra lui-même (callback d'image), pas sur les
    seules images envoyées : la page en demande parfois peu par seconde (grande
    zone en 16 bits), ce qui retardait le suivi par rapport à la vue Lucky.
    Une mesure au plus tous les MEASURE_S, une seule à la fois, et
    seulement si une page Multicam lit le flux (sinon c'est peut-être la vue
    Lucky de Rpicamera3, qui a son propre suivi)."""

    def __init__(self, app, t) -> None:
        self.app, self.t = app, t
        self._busy = False
        self._last = 0.0

    def __call__(self, request) -> None:
        from backend.modes.lucky_stack.crop_tracker import MEASURE_S
        now = time.monotonic()
        if (self._busy or not self.t.enabled or now - self._last < MEASURE_S
                or getattr(self.app.state, "raw_clients", 0) <= 0):
            return
        self._busy, self._last = True, now
        request.acquire()
        try:
            _track_pool.submit(self._measure, request)
        except RuntimeError:
            request.release()
            self._busy = False

    def _measure(self, request) -> None:
        from picamera2 import MappedArray
        try:
            cam = self.t.camera
            mode = cam.current_raw_mode
            if tuple(request.config["raw"]["size"]) != tuple(mode.size):
                return   # changement de mode en cours
            ts = int(request.get_metadata().get("SensorTimestamp", 0))
            if ts and self.t.in_move(ts, count=False):
                return   # image prise pendant un déplacement : position incertaine
            with MappedArray(request, "raw") as m:
                w, h = mode.delivered_size
                self.t.measure(m.array.view(np.uint16)[:h, :w])
        except Exception:
            log.exception("[ws/raw] suivi : mesure en échec")
        finally:
            request.release()
            self._busy = False


_feed: _TrackFeed | None = None


def tracker(app):
    global _tracker, _feed
    camera = app.state.camera
    if _tracker is None or _tracker.camera is not camera:
        from backend.modes.lucky_stack.crop_tracker import CropTracker
        if _feed is not None and _tracker is not None:
            _tracker.camera.remove_frame_callback(_feed)
        _tracker = CropTracker(camera, lambda: "auto")
        _feed = _TrackFeed(app, _tracker)
        camera.add_frame_callback(_feed)
    return _tracker


def _tracked(camera, meta) -> bool:
    """False = image prise pendant un déplacement de la fenêtre (à ne pas
    envoyer) ; la mesure elle-même se fait dans _TrackFeed."""
    t = _tracker
    if t is None or t.camera is not camera:
        return True
    ts = int(meta.get("SensorTimestamp", 0))
    return not (ts and t.in_move(ts))


class _TrackBody(BaseModel):
    enabled: bool


@router.post("/api/mc/track")
async def track_set(body: _TrackBody, request: Request) -> dict:
    t = tracker(request.app)
    t.set_enabled(body.enabled)
    return t.status()


@router.get("/api/mc/track")
async def track_get(request: Request) -> dict:
    return tracker(request.app).status()


@router.get("/api/mc/snapshot.jpg")
async def snapshot(request: Request) -> Response:
    """Image ACTUELLE du capteur pour tracer la zone : l'aperçu
    /preview.mjpeg est figé tant qu'une page Multicam lit le flux."""
    camera = request.app.state.camera
    async with _capture_lock:
        try:
            jpeg = await asyncio.get_event_loop().run_in_executor(None, camera.capture_preview_jpeg)
        except Exception as exc:
            return Response(str(exc), status_code=503)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _capture_and_encode(camera, roi=None, bit_depth: int = 16, compression: str = "none"):
    """Capture + recadrage ROI + encodage — thread pool, jamais asyncio."""
    t_cap = time.monotonic()
    raw, meta = camera.capture_raw_u16()
    for _ in range(8):   # images prises pendant un déplacement de la fenêtre : suivantes
        if _tracked(camera, meta):
            break
        raw, meta = camera.capture_raw_u16()
    t_unpack = time.monotonic()
    box = _center_box(raw.shape[1], raw.shape[0], roi)
    data = _extract_raw(raw, box, bit_depth)
    h, w = data.shape
    timing = {
        "black_level": _black_level(meta, camera),
        "capture_ms": (t_unpack - t_cap) * 1000,
        "unpack_ms": (time.monotonic() - t_unpack) * 1000,
    }
    return _encode_raw(data, compression, timing), h, w, timing


class PreselectStream:
    """Présélection RAW sans rater d'images (reprise de Multicam) : le
    callback caméra confie chaque image à des threads qui calculent le score
    directement dans le buffer caméra (MappedArray, sans copie) ; seules les
    images retenues sont extraites et mises en file d'envoi. Au plus WORKERS
    images en calcul : au-delà, l'image passe (compteur skipped)."""
    WORKERS = 3
    QUEUE = 4

    def __init__(self, camera, presel: Preselector, roi, bit_depth: int) -> None:
        self.camera, self.presel, self.roi, self.bit_depth = camera, presel, roi, bit_depth
        self._slots = threading.Semaphore(self.WORKERS)
        self._pool = ThreadPoolExecutor(self.WORKERS, thread_name_prefix="presel")
        self._ready: deque = deque(maxlen=self.QUEUE)
        self._cond = threading.Condition()
        self._stopped = False
        camera.add_frame_callback(self._on_frame)

    def _on_frame(self, request) -> None:
        if self._stopped:
            return
        if not self._slots.acquire(blocking=False):
            self.presel.skipped += 1
            return
        request.acquire()
        try:
            self._pool.submit(self._score, request)
        except RuntimeError:
            request.release()
            self._slots.release()

    def _score(self, request) -> None:
        from picamera2 import MappedArray

        try:
            cam = self.camera
            mode = cam.current_raw_mode
            if tuple(request.config["raw"]["size"]) != tuple(mode.size):
                return   # changement de mode en cours
            meta = request.get_metadata()
            with MappedArray(request, "raw") as m:
                w, h = mode.delivered_size
                raw = m.array.view(np.uint16)[:h, :mode.size[0]]   # octets (h, stride) → uint16
                # Modes à crop_width (IMX327 540p/480p) : le RAW n'est pas encore
                # recadré ici — décaler la boîte d'autant (comme Multicam).
                box = list(_center_box(w, h, self.roi))
                box[0] += (mode.size[0] - w) // 2
                box = tuple(box)
                if not _tracked(cam, meta):
                    return
                score = _sharpness(_green_msb8(raw, box, cam.bayer_pattern))
                if not self.presel.accepts(score):
                    return
                data = _extract_raw(raw, box, self.bit_depth)
            with self._cond:
                self._ready.append((data, meta, score))
                self._cond.notify()
        except Exception:
            log.exception("[ws/raw] présélection : image en échec")
        finally:
            request.release()
            self._slots.release()

    def next_payload(self, compression: str):
        t0 = time.monotonic()
        timeout = 3.0 + 4 * self.camera.exposure_us / 1e6
        with self._cond:
            if not self._cond.wait_for(lambda: self._ready or self._stopped, timeout):
                raise RuntimeError("présélection : aucune image retenue de la caméra")
            if self._stopped:
                raise RuntimeError("présélection arrêtée")
            data, meta, score = self._ready.popleft()
        self.presel.sent += 1
        h, w = data.shape
        timing = {
            "black_level": _black_level(meta, self.camera),
            "capture_ms": (time.monotonic() - t0) * 1000,
            "unpack_ms": 0.0,
            "presel_score": score,
        }
        return _encode_raw(data, compression, timing), h, w, timing

    def stop(self) -> None:
        self._stopped = True
        self.camera.remove_frame_callback(self._on_frame)
        with self._cond:
            self._cond.notify_all()
        self._pool.shutdown(wait=True)


def _capture_and_encode_isp(camera, roi=None, img_format: str = "jpeg",
                            presel: Preselector | None = None):
    """Image ISP ("main", déjà débayérisée) recadrée, en JPEG/PNG."""
    t_cap = time.monotonic()

    def score(frame) -> float:
        return _sharpness(_center_crop(frame, roi)[0::2, 0::2, 1])

    frame, sharpness, tries = _select(camera.capture_frame, score, presel)
    t_capture_done = time.monotonic()
    frame = _center_crop(frame, roi)
    h, w = frame.shape[0], frame.shape[1]
    ext = ".png" if img_format == "png" else ".jpg"
    params = [] if img_format == "png" else [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY]
    ok, buf = cv2.imencode(ext, frame, params)
    t_done = time.monotonic()
    if not ok:
        raise RuntimeError(f"échec encodage {img_format}")
    payload = buf.tobytes()
    timing = {
        "capture_ms": (t_capture_done - t_cap) * 1000, "unpack_ms": 0.0,
        "tobytes_ms": (t_done - t_capture_done) * 1000, "payload_bytes": len(payload),
        "presel_score": sharpness, "presel_tries": tries,
    }
    return payload, h, w, timing


@router.websocket("/ws/raw")
async def ws_raw(websocket: WebSocket) -> None:
    await websocket.accept()
    app = websocket.app
    if getattr(app.state, "camera_error", None):
        await websocket.send_text(json.dumps({"cmd": "error", "detail": "caméra indisponible"}))
        await websocket.close()
        return

    app.state.raw_clients += 1
    # La preview JPEG se tait tant qu'une page Multicam lit le capteur
    # (deux captures concurrentes sur un picamera2 s'effondrent en cadence).
    pause_preview(app)
    log.info("[ws/raw] client connecté — raw_clients=%d", app.state.raw_clients)

    fps = float(_DEFAULT_FPS)
    credits: int | None = None
    credit_event = asyncio.Event()
    running = True
    roi: tuple[int, int] | None = None
    bit_depth = 16
    img_format = "raw"
    compression = "none"
    presel: Preselector | None = None
    loop = asyncio.get_event_loop()
    frame_count = 0

    async def recv_loop() -> None:
        nonlocal fps, running, roi, bit_depth, img_format, credits, compression, presel
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                cmd = msg.get("cmd")
                if cmd == "credit":
                    try:
                        credits = (credits or 0) + max(0, int(msg.get("n", 1)))
                        credit_event.set()
                    except (ValueError, TypeError):
                        pass
                elif cmd == "set_rate":
                    fps = max(0.1, min(_MAX_FPS, float(msg.get("fps", _DEFAULT_FPS))))
                elif cmd == "set_roi":
                    try:
                        rw = int(msg["w"]) if msg.get("w") else None
                        rh = int(msg["h"]) if msg.get("h") else None
                        roi = (rw & ~1, rh & ~1) if (rw and rh and rw > 0 and rh > 0) else None
                        if presel is not None:
                            presel = Preselector(presel.keep)
                    except (KeyError, ValueError, TypeError):
                        pass
                elif cmd == "set_bitdepth":
                    try:
                        bit_depth = 8 if int(msg.get("bit_depth", 16)) == 8 else 16
                    except (ValueError, TypeError):
                        pass
                elif cmd == "set_format":
                    fmt = msg.get("format", "raw")
                    img_format = fmt if fmt in ("raw", "jpeg", "png") else "raw"
                    if presel is not None:
                        presel = Preselector(presel.keep)
                elif cmd == "set_preselect":
                    try:
                        keep = float(msg.get("keep") or 0)
                    except (ValueError, TypeError):
                        keep = 0.0
                    presel = Preselector(keep) if 0 < keep < 1 else None
                elif cmd == "set_compression":
                    codec = msg.get("codec", "none")
                    compression = "zstd" if codec == "zstd" and zstd.available() else "none"
                elif cmd == "stop":
                    running = False
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as e:
            log.warning("[ws/raw] réception : %s", e)

    recv_task = asyncio.create_task(recv_loop())
    await asyncio.sleep(0.05)   # laisser passer les commandes initiales
    stream: PreselectStream | None = None

    def preselect_stream(cur_presel, cur_roi, cur_bit_depth) -> PreselectStream:
        nonlocal stream
        if stream is not None and (stream.presel is not cur_presel or stream.roi != cur_roi
                                   or stream.bit_depth != cur_bit_depth):
            stream.stop()
            stream = None
        if stream is None:
            stream = PreselectStream(app.state.camera, cur_presel, cur_roi, cur_bit_depth)
        return stream

    def stop_stream() -> None:
        nonlocal stream
        if stream is not None:
            stream.stop()
            stream = None

    async def produce():
        t0 = loop.time()
        camera = app.state.camera
        # Instantané des réglages pour CETTE image (recv_loop peut les changer
        # pendant l'attente ci-dessous — bug réel observé chez Multicam).
        cur_roi, cur_bit_depth, cur_format, cur_presel = roi, bit_depth, img_format, presel
        cur_compression = compression if cur_format == "raw" else "none"
        if cur_format == "raw" and cur_presel is not None:
            payload, h, w, timing = await loop.run_in_executor(
                None, preselect_stream(cur_presel, cur_roi, cur_bit_depth).next_payload, cur_compression)
        else:
            stop_stream()
            async with _capture_lock:
                if cur_format == "raw":
                    payload, h, w, timing = await loop.run_in_executor(
                        None, _capture_and_encode, camera, cur_roi, cur_bit_depth, cur_compression)
                else:
                    payload, h, w, timing = await loop.run_in_executor(
                        None, _capture_and_encode_isp, camera, cur_roi, cur_format, cur_presel)
        meta_json = json.dumps({
            "w": w, "h": h, "ExposureTime": camera.exposure_us, "AnalogueGain": camera.gain,
            "width": w, "height": h, "gain": camera.gain, "exposure_us": camera.exposure_us,
            "hcg": getattr(camera, "hcg", False),
            "exposure_ms": round(camera.exposure_us / 1000, 3), "bayer": camera.bayer_pattern,
            "sensor": camera.sensor.upper(), "bit_depth": cur_bit_depth, "format": cur_format,
            "compression": cur_compression, "black_level": timing.get("black_level"), "ts": t0,
            **({"presel_keep": cur_presel.keep, "presel_score": timing["presel_score"],
                "presel_analyzed": cur_presel.analyzed, "presel_sent": cur_presel.sent,
                "presel_skipped": cur_presel.skipped} if cur_presel is not None else {}),
        }).encode()
        if len(meta_json) % 2:   # aligne la charge utile sur 2 octets (Uint16Array)
            meta_json += b" "
        return struct.pack(">I", len(meta_json)) + meta_json + payload, timing, t0

    async def take_credit() -> bool:
        nonlocal credits
        while credits <= 0 and running and not recv_task.done():
            credit_event.clear()
            try:
                await asyncio.wait_for(credit_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
        if not running or recv_task.done():
            return False
        credits -= 1
        return True

    # Mode crédits : l'image suivante est produite pendant l'envoi de la
    # précédente (capteur, CPU et liaison en parallèle).
    pending: asyncio.Task | None = None
    try:
        while running:
            if pending is None:
                if credits is not None and not await take_credit():
                    break
                pending = asyncio.create_task(produce())
            try:
                task, pending = pending, None
                message, timing, t0 = await asyncio.shield(task)
            except asyncio.CancelledError:
                pending = task
                raise
            except Exception as e:
                log.warning("[ws/raw] capture : %s", e)
                await asyncio.sleep(0.5)
                continue
            if credits is not None and credits > 0 and running and not recv_task.done():
                credits -= 1
                pending = asyncio.create_task(produce())
            try:
                t_send = loop.time()
                await websocket.send_bytes(message)
                frame_count += 1
                if frame_count <= 5 or frame_count % 50 == 0:
                    log.info("[ws/raw] #%d cap=%.0fms ext=%.0fms zstd=%.0fms envoi=%.0fms %.1fko %s",
                             frame_count, timing["capture_ms"], timing["unpack_ms"],
                             timing.get("compress_ms", 0.0), (loop.time() - t_send) * 1000,
                             timing["payload_bytes"] / 1024,
                             f"fps={fps:.1f}" if credits is None else "crédits")
            except WebSocketDisconnect:
                break
            except RuntimeError as e:
                if "websocket" in str(e).lower():
                    break
                log.warning("[ws/raw] envoi : %s", e)
                await asyncio.sleep(0.5)
                continue
            if credits is None:
                wait = (1.0 / fps) - (loop.time() - t0)
                if wait > 0:
                    await asyncio.sleep(wait)
    finally:
        recv_task.cancel()
        if pending is not None:
            # Ne pas annuler une capture d'avance (elle tient le verrou caméra)
            _orphans.add(pending)
            pending.add_done_callback(_discard_orphan)
        stop_stream()
        app.state.raw_clients = max(0, app.state.raw_clients - 1)
        if app.state.raw_clients == 0:
            resume_preview(app)
        log.info("[ws/raw] client parti — raw_clients=%d", app.state.raw_clients)

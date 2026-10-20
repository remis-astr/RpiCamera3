"""Preview JPEG live — boucle de capture en arrière-plan + flux MJPEG.

But de cette première brique : juste assez pour tester la réactivité d'une
UI HTML (slider de gain + image live) sur l'écran tactile local du Pi 5,
avant d'investir dans un mode métier complet. La boucle tourne dans un
thread (les appels picamera2 sont bloquants, pas de bénéfice à les rendre
asyncio) ; l'endpoint HTTP ne fait que relire la dernière image produite.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

log = logging.getLogger(__name__)

router = APIRouter()

PREVIEW_FPS = 10
# La boucle ne capture que si quelqu'un regarde : flux MJPEG ouvert, ou
# lecture via get_preview_jpeg() (Collimation, Polar) depuis moins de
# PREVIEW_IDLE_S. Sinon 10 captures + encodages JPEG par seconde pour
# personne (~75 % d'un cœur, mesuré fenêtre fermée).
PREVIEW_IDLE_S = 5.0


def get_preview_jpeg(app):
    """Dernier JPEG de preview, en signalant qu'il est demandé (réveille la
    boucle si elle dormait faute de spectateur)."""
    app.state.preview_last_demand = time.monotonic()
    return getattr(app.state, "last_preview_jpeg", None)


def start_preview_loop(app) -> None:
    app.state.last_preview_jpeg = None
    app.state.preview_last_demand = time.monotonic()
    stop_event = threading.Event()
    app.state.preview_stop_event = stop_event
    # Mise en pause : un mode qui consomme la caméra en continu (Lucky live,
    # enregistrement vidéo) met la preview en pause pour ne pas se disputer le
    # capteur avec elle (deux captures concurrentes sur un seul picamera2 se
    # sérialisent et s'effondrent en cadence — mesuré ~1 fps au lieu de 10).
    pause_event = threading.Event()
    app.state.preview_pause_event = pause_event

    def _loop() -> None:
        camera = app.state.camera
        period = 1.0 / PREVIEW_FPS
        while not stop_event.is_set():
            if pause_event.is_set():
                time.sleep(0.2)
                continue
            if time.monotonic() - app.state.preview_last_demand > PREVIEW_IDLE_S:
                time.sleep(0.2)   # personne ne regarde : pas de capture
                continue
            t0 = time.monotonic()
            try:
                app.state.last_preview_jpeg = camera.capture_preview_jpeg()
            except Exception:
                if getattr(camera, "_picam2", True) is None:
                    time.sleep(0.2)   # caméra en réouverture (fenêtre roi) : attendre
                    continue
                log.exception("Échec capture preview")
                time.sleep(1.0)
                continue
            elapsed = time.monotonic() - t0
            time.sleep(max(0.0, period - elapsed))

    thread = threading.Thread(target=_loop, daemon=True, name="preview-loop")
    thread.start()
    app.state.preview_thread = thread


def pause_preview(app) -> None:
    ev = getattr(app.state, "preview_pause_event", None)
    if ev is not None:
        ev.set()


def resume_preview(app) -> None:
    ev = getattr(app.state, "preview_pause_event", None)
    if ev is not None:
        ev.clear()


def stop_preview_loop(app) -> None:
    stop_event = getattr(app.state, "preview_stop_event", None)
    if stop_event is not None:
        stop_event.set()


@router.get("/preview.mjpeg")
async def preview_mjpeg(request: Request) -> StreamingResponse:
    boundary = "frame"

    async def generate():
        period = 1.0 / PREVIEW_FPS
        while True:
            jpeg = get_preview_jpeg(request.app)
            if jpeg is not None:
                yield (
                    f"--{boundary}\r\n"
                    f"Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n\r\n"
                ).encode("ascii") + jpeg + b"\r\n"
            await asyncio.sleep(period)

    return StreamingResponse(
        generate(), media_type=f"multipart/x-mixed-replace; boundary={boundary}"
    )

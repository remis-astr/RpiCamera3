from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from backend.camera.controller import CameraController
from backend.config import load_config
from backend.storage import Storage
from backend.api import idle_watchdog
from backend.api.routes_capture import router as capture_router
from backend.api.routes_collimation import router as collimation_router
from backend.api.routes_control import router as control_router
from backend.api.routes_guide import router as guide_router
from backend.api.routes_files import router as files_router
from backend.api.routes_galaxy import router as galaxy_router
from backend.api.routes_gallery import router as gallery_router
from backend.api.routes_health import router as health_router
from backend.api.routes_jsk import router as jsk_router
from backend.api.routes_live import router as live_router
from backend.api.routes_lucky import router as lucky_router
from backend.api.routes_m8s import router as m8s_router
from backend.api.routes_minicam import router as minicam_router
from backend.api.routes_recording import router as recording_router
from backend.api.routes_sky import router as sky_router
from backend.api.routes_system import router as system_router
from backend.api.routes_network import router as network_router
from backend.api.routes_polar import router as polar_router
from backend.api.routes_preview import router as preview_router, start_preview_loop, stop_preview_loop
from backend.api.routes_static import router as static_router
from backend.multicam.control import router as mc_control_router
from backend.multicam.pages import router as mc_pages_router
from backend.multicam.raw_stream import router as mc_raw_router

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent.parent / "web"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    cfg = load_config()
    app.state.ui_name = cfg["ui"]["name"]
    app.state.role_mode = cfg["role"]["mode"]
    app.state.storage = Storage(cfg["storage"]["base"])
    app.state.minicam_address = cfg["minicam"]["address"]
    app.state.minicam_frame_path = cfg["minicam"].get("frame_path", "/preview_frame.jpg")
    app.state.minicam_ui_url = cfg["minicam"]["ui_url"]
    app.state.m8s_address = cfg["m8s"]["address"]
    app.state.raw_clients = 0
    app.state.guide_hold_until = 0.0

    camera = CameraController(cfg["camera"]["sensor"], cfg["camera"]["raw_mode"],
                              gain=cfg["camera"]["default_gain"],
                              exposure_us=int(cfg["camera"]["default_exposure_ms"] * 1000))
    app.state.camera = camera
    app.state.camera_error = None
    try:
        camera.open()
    except Exception as exc:
        # Un échec caméra ne doit jamais empêcher l'API de démarrer : l'UI
        # (sélecteur de capteur, diagnostic) doit rester joignable pour
        # permettre de corriger la situation à distance.
        log.exception("Caméra indisponible au démarrage")
        app.state.camera_error = str(exc)
    else:
        start_preview_loop(app)
    app.state.ui_seen = {}
    watchdog = asyncio.create_task(idle_watchdog.run(app))

    yield

    watchdog.cancel()
    stop_preview_loop(app)
    galaxy = getattr(app.state, "galaxy", None)
    if galaxy is not None:
        galaxy.shutdown()
    collimation = getattr(app.state, "collimation", None)
    if collimation is not None:
        collimation.stop()
    polar = getattr(app.state, "polar", None)
    if polar is not None:
        polar.shutdown()
    camera.close()


class COOPCOEPMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def create_app() -> FastAPI:
    app = FastAPI(title="rpicamera3", version="0.1.0", lifespan=lifespan)
    app.add_middleware(COOPCOEPMiddleware)
    app.include_router(static_router)
    app.include_router(health_router)
    app.include_router(capture_router)
    app.include_router(control_router)
    app.include_router(guide_router)
    app.include_router(preview_router)
    app.include_router(minicam_router)
    app.include_router(m8s_router)
    app.include_router(gallery_router)
    app.include_router(recording_router)
    app.include_router(sky_router)
    app.include_router(lucky_router)
    app.include_router(live_router)
    app.include_router(jsk_router)
    app.include_router(galaxy_router)
    app.include_router(collimation_router)
    app.include_router(polar_router)
    app.include_router(network_router)
    app.include_router(files_router)
    app.include_router(system_router)
    # Mode distant « navigateur » : pages Multicam + leurs canaux
    app.include_router(mc_raw_router)
    app.include_router(mc_control_router)
    app.include_router(mc_pages_router)
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    return app


app = create_app()

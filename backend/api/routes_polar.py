"""Routes de la mise en station (Polar Align) d'une table équatoriale."""
from __future__ import annotations

import asyncio

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.routes_m8s import goto_sync, rotate_ra_sync, tracking_sync
from backend.api.routes_preview import get_preview_jpeg
from backend.modes.minicam.polar_controller import PolarController

router = APIRouter(prefix="/api/polar")


def _minicam_source(app) -> tuple[str, str] | None:
    """(base, chemin d'image) du chercheur MiniCam : [minicam] address si
    réglée, sinon la caméra guide derrière le M8S (port 8000 du M8S, relais
    vers la Minicam en USB : images et IMU /ws/imu), à l'adresse où le relais
    /m8s a trouvé le M8S (Wi-Fi MULTICAM ou CPL)."""
    addr = (getattr(app.state, "minicam_address", "") or "").strip()
    if not addr:
        from backend.api.routes_m8s import guide_cam_base_sync
        base = guide_cam_base_sync(app)
        return (base, "/preview_frame.jpg") if base else None
    if not addr.startswith("http"):
        addr = "http://" + addr
    return addr.rstrip("/"), getattr(app.state, "minicam_frame_path", None) or "/preview_frame.jpg"


def _controller(request: Request) -> PolarController:
    ctrl = getattr(request.app.state, "polar", None)
    if ctrl is None:
        app = request.app

        def _binned() -> bool:
            cam = getattr(app.state, "camera", None)
            try:
                return bool(cam.current_raw_mode.binned)
            except Exception:
                return False

        ctrl = PolarController(
            app.state.storage.base / "polar.json",
            minicam_url_getter=lambda: _minicam_source(app),
            preview_getter=lambda: get_preview_jpeg(app),
            camera_binned_getter=_binned,
            ra_rotator=lambda deg, direction, abort, progress: rotate_ra_sync(app, deg, direction, abort, progress),
            mount_tracking=lambda on=None: tracking_sync(app, on),
            mount_goto=lambda ra, dec, abort: goto_sync(app, ra, dec, abort))
        app.state.polar = ctrl
    return ctrl


class SettingsBody(BaseModel):
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    source: Literal["minicam", "camera"] | None = None
    n_captures: int | None = Field(None, ge=3, le=6)
    minicam_focal_mm: float | None = Field(None, gt=0, le=5000)
    minicam_pixel_um: float | None = Field(None, gt=0, le=30)
    minicam_max_stars: int | None = Field(None, ge=10, le=2000)
    camera_focal_mm: float | None = Field(None, gt=0, le=10000)
    camera_pixel_um: float | None = Field(None, gt=0, le=30)
    camera_max_stars: int | None = Field(None, ge=10, le=2000)
    support: Literal["table", "mount"] | None = None
    mount_travel_deg: float | None = Field(None, ge=10, le=90)
    mount_dir: Literal["w", "e"] | None = None
    mount_auto: bool | None = None


class ClockBody(BaseModel):
    utc_ms: float


class PhaseBody(BaseModel):
    phase: Literal["setup", "result", "live", "adjust"]


def _err(exc: Exception, code: int = 409) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=code)


@router.post("/settings")
async def settings(body: SettingsBody, request: Request) -> JSONResponse:
    return JSONResponse({"settings": _controller(request).update_settings(**body.model_dump())})


@router.post("/clock")
async def clock(body: ClockBody, request: Request) -> JSONResponse:
    return JSONResponse({"offset_s": round(_controller(request).set_clock(body.utc_ms), 1)})


@router.post("/start")
async def start(request: Request) -> JSONResponse:
    try:
        await asyncio.to_thread(_controller(request).start_cycle, False)
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.post("/auto")
async def auto(request: Request) -> JSONResponse:
    """Monture : reprend le cycle automatique (après une pose non résolue)."""
    try:
        _controller(request).resume_auto()
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.post("/verify")
async def verify(request: Request) -> JSONResponse:
    try:
        await asyncio.to_thread(_controller(request).start_cycle, True)
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.post("/capture")
async def capture(request: Request) -> JSONResponse:
    try:
        _controller(request).capture()
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.post("/cancel")
async def cancel(request: Request) -> JSONResponse:
    await asyncio.to_thread(_controller(request).cancel)
    return JSONResponse({"ok": True})


@router.post("/phase")
async def phase(body: PhaseBody, request: Request) -> JSONResponse:
    try:
        # Quitter le réglage sur l'image attend la fin de la résolution en cours
        await asyncio.to_thread(_controller(request).set_phase, body.phase)
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.post("/goto")
async def goto(request: Request) -> JSONResponse:
    """Monture + M8S : GoTo vers la Polaire avant le réglage sur l'image."""
    try:
        await asyncio.to_thread(_controller(request).goto_pole)
    except RuntimeError as exc:
        return _err(exc)
    return JSONResponse({"ok": True})


@router.get("/adjust.jpg")
async def adjust_jpg(request: Request) -> Response:
    jpeg = _controller(request).adjust_jpeg()
    if jpeg is None:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    return JSONResponse(_controller(request).status())

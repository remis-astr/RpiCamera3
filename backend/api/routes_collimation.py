"""Routes du mode Collimation — détection des cercles Newton sur la preview."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.idle_watchdog import mark_seen
from backend.api.routes_preview import get_preview_jpeg
from backend.api.routes_files import resolve_ref
from backend.modes.collimation.controller import CollimationController

router = APIRouter(prefix="/api/collim")

CircleName = Literal["focuser", "secondary", "primary", "camera"]
_IMAGE_EXTS = {".png", ".jpg", ".jpeg"}


def _controller(request: Request) -> CollimationController:
    ctrl = getattr(request.app.state, "collimation", None)
    if ctrl is None:
        app = request.app
        ctrl = CollimationController(
            jpeg_getter=lambda: get_preview_jpeg(app))
        app.state.collimation = ctrl
    return ctrl


class CircleCfg(BaseModel):
    enabled: bool | None = None
    min_pct: int | None = Field(None, ge=1, le=49)
    max_pct: int | None = Field(None, ge=2, le=50)


class ConfigBody(BaseModel):
    sensitivity: int | None = Field(None, ge=1, le=10)
    detect_interval: int | None = Field(None, ge=1, le=10)
    circles: dict[CircleName, CircleCfg] | None = None


class LockBody(BaseModel):
    name: CircleName
    locked: bool


class PlaceBody(BaseModel):
    name: CircleName
    cx: float
    cy: float
    r: float = Field(..., gt=0)


class FileBody(BaseModel):
    rel: str


@router.post("/live")
async def start_live(request: Request) -> JSONResponse:
    mark_seen(request.app, "collimation")
    _controller(request).start_live()
    return JSONResponse({"started": "live"})


@router.post("/file")
async def start_file(body: FileBody, request: Request) -> JSONResponse:
    path = resolve_ref(request.app, body.rel)
    if path is None or path.suffix.lower() not in _IMAGE_EXTS:
        return JSONResponse({"error": "image introuvable"}, status_code=404)
    mark_seen(request.app, "collimation")
    try:
        _controller(request).start_file(path)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"started": "file", "file": path.name})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    _controller(request).stop()
    return JSONResponse({"stopped": True})


@router.post("/config")
async def config(body: ConfigBody, request: Request) -> JSONResponse:
    circles = None if body.circles is None else {
        k: v.model_dump() for k, v in body.circles.items()}
    _controller(request).configure(body.sensitivity, body.detect_interval, circles)
    return JSONResponse({"ok": True})


@router.post("/lock")
async def lock(body: LockBody, request: Request) -> JSONResponse:
    _controller(request).lock(body.name, body.locked)
    return JSONResponse({"ok": True})


@router.post("/place")
async def place(body: PlaceBody, request: Request) -> JSONResponse:
    _controller(request).place(body.name, body.cx, body.cy, body.r)
    return JSONResponse({"ok": True})


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    mark_seen(request.app, "collimation")
    return JSONResponse(_controller(request).status())


@router.get("/source.jpg")
async def source_jpg(request: Request) -> Response:
    """Photo analysée (source fichier), quel que soit son dossier d'origine."""
    import cv2

    rgb = _controller(request)._file_rgb
    if rgb is None:
        return Response(status_code=404)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 90])
    return Response(content=buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

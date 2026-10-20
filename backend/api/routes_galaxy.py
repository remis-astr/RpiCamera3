"""Routes du mode Galaxy — filtre de structure sur le stack Live ou un fichier."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.routes_files import resolve_ref
from backend.modes.galaxy.controller import GalaxyController

router = APIRouter(prefix="/api/galaxy")

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".fits", ".fit"}


def _controller(request: Request) -> GalaxyController:
    ctrl = getattr(request.app.state, "galaxy", None)
    if ctrl is None:
        app = request.app
        ctrl = GalaxyController(app.state.storage,
                                livestack_getter=lambda: getattr(app.state, "livestack", None))
        app.state.galaxy = ctrl
    return ctrl


class GalaxyParams(BaseModel):
    galaxy_type: int | None = Field(None, ge=0, le=2)
    star_reduction: float | None = Field(None, ge=0.0, le=1.0)
    star_kernel: int | None = Field(None, ge=3, le=15)
    sigma_min: float | None = Field(None, ge=1.0, le=100.0)
    sigma_max: float | None = Field(None, ge=2.0, le=150.0)
    enhancement: float | None = Field(None, ge=0.0, le=5.0)
    usm_strength: float | None = Field(None, ge=0.0, le=5.0)
    n_scales: int | None = Field(None, ge=2, le=6)
    # Fusion HDR par image avant empilement (suivi du Live) ; 1 = coupée
    fusion_levels: int | None = Field(None, ge=1, le=8)
    fusion_weights: list[int] | None = Field(None, max_length=8)


class PresetBody(BaseModel):
    preset: int = Field(..., ge=0, le=2)


class FileBody(BaseModel):
    rel: str


@router.post("/config")
async def config(body: GalaxyParams, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.configure(**body.model_dump())
    if body.fusion_levels is not None or body.fusion_weights is not None:
        ctrl.set_fusion(body.fusion_levels, body.fusion_weights)
    return JSONResponse({"ok": True, "params": ctrl.params()})


@router.post("/preset")
async def preset(body: PresetBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.apply_preset(body.preset)
    return JSONResponse({"ok": True, "params": ctrl.params()})


@router.post("/source/live")
async def source_live(request: Request) -> JSONResponse:
    _controller(request).use_live()
    return JSONResponse({"source": "live"})


@router.post("/source/file")
async def source_file(body: FileBody, request: Request) -> JSONResponse:
    path = resolve_ref(request.app, body.rel)
    if path is None or path.suffix.lower() not in _IMAGE_EXTS:
        return JSONResponse({"error": "image introuvable"}, status_code=404)
    try:
        _controller(request).use_file(path)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"source": "file", "file": path.name})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    _controller(request).stop()
    return JSONResponse({"stopped": True})


class SaveBody(BaseModel):
    formats: list[Literal["png", "fits"]] = Field(default_factory=lambda: ["png"], min_length=1)


@router.post("/save")
async def save(request: Request, body: SaveBody | None = None) -> JSONResponse:
    try:
        return JSONResponse({"saved": _controller(request).save(tuple((body or SaveBody()).formats))})
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    return JSONResponse(_controller(request).status())


@router.get("/image.jpg")
async def image_jpg(request: Request, before: int = 0) -> Response:
    ctrl = _controller(request)
    jpeg = ctrl.before_jpeg if before else ctrl.after_jpeg
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

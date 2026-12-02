"""Routes du mode Live Stack — pilotage live/rejeu + affichage du stack."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.routes_files import resolve_ref
from backend.api.modes_memory import release_others
from backend.api.routes_preview import pause_preview, resume_preview
from backend.modes.live_stack.config import AlignmentMode, LiveStackConfig
from backend.modes.live_stack.controller import LiveStackController

router = APIRouter(prefix="/api/live")


def _controller(request: Request) -> LiveStackController:
    ctrl = getattr(request.app.state, "livestack", None)
    if ctrl is None:
        ctrl = LiveStackController(request.app.state.storage)
        request.app.state.livestack = ctrl
    return ctrl


class StartBody(BaseModel):
    engine: Literal["rpicamera3", "multicam"] = "rpicamera3"   # multicam = DSO de Multicam sous Node
    alignment_mode: Literal["none", "translation", "rotation", "affine"] = AlignmentMode.ROTATION
    stacking_method: str = "mean"                  # mean | kappa_sigma | winsorized
    stacking_kappa: float = Field(2.5, ge=1.0, le=5.0)   # kappa_sigma / winsorized
    min_stars: int = Field(10, ge=1, le=200)
    star_sigma: float = Field(5.0, ge=2.0, le=20.0)  # seuil de détection (σ au-dessus du fond)


class LiveBody(StartBody):
    save_raw: bool = False          # poses brutes en FITS dans poses/<objet>_<date>/
    object_name: str = Field("", max_length=80)


class ReplayBody(StartBody):
    rel: str
    bl_scale: float = 1.0


def _apply(ctrl: LiveStackController, body: StartBody) -> None:
    cfg = LiveStackConfig(alignment_mode=body.alignment_mode, stacking_method=body.stacking_method,
                          stacking_kappa=body.stacking_kappa)
    cfg.quality.min_stars = body.min_stars
    cfg.quality.star_detection_sigma = body.star_sigma
    ctrl.config = cfg
    ctrl.use_engine(body.engine)


@router.post("/live")
async def start_live(body: LiveBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "live")
    _apply(ctrl, body)
    pause_preview(request.app)
    camera = request.app.state.camera
    await asyncio.to_thread(camera.set_raw_only, "live", True)   # aperçu du stack à la place
    try:
        ctrl.start_live(camera, save_raw=body.save_raw, object_name=body.object_name)
    except Exception:
        await asyncio.to_thread(camera.set_raw_only, "live", False)
        resume_preview(request.app)
        raise
    return JSONResponse({"started": "live"})


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "live")
    path = resolve_ref(request.app, body.rel)
    if path is None:
        return JSONResponse({"error": "fichier/dossier introuvable"}, status_code=404)
    _apply(ctrl, body)
    ctrl.bl_scale = body.bl_scale
    ctrl.start_replay(str(path), bl_scale=body.bl_scale)
    return JSONResponse({"started": "replay", "source": path.name})


class StretchBody(BaseModel):
    method: str | None = Field(None, pattern="^(gamma|asinh|ghs|auto)$")   # auto : Live/Galaxy
    auto_target: float | None = Field(None, ge=0.02, le=0.5)
    black_pct: float | None = Field(None, ge=0.0, le=50.0)
    white_pct: float | None = Field(None, ge=50.0, le=100.0)
    gamma: float | None = Field(None, ge=0.05, le=3.0)
    asinh_factor: float | None = Field(None, ge=1.0, le=500.0)
    ghs_D: float | None = Field(None, ge=0.0, le=10.0)
    ghs_b: float | None = Field(None, ge=-5.0, le=20.0)
    ghs_SP: float | None = Field(None, ge=0.0, le=1.0)
    ghs_LP: float | None = Field(None, ge=0.0, le=1.0)
    ghs_HP: float | None = Field(None, ge=0.0, le=1.0)


@router.post("/stretch")
async def stretch(body: StretchBody, request: Request) -> JSONResponse:
    """Étirement d'affichage du stack (aperçu + PNG) — ré-affiche aussitôt."""
    params = _controller(request).set_stretch(**body.model_dump())
    return JSONResponse({"stretch": params})


class ColorBody(BaseModel):
    neutral_bg: bool | None = None
    wb_auto: bool | None = None
    wb_r: float | None = Field(None, ge=0.25, le=4.0)   # gain touché → balance manuelle
    wb_b: float | None = Field(None, ge=0.25, le=4.0)
    scnr: bool | None = None
    gradient: bool | None = None
    gradient_degree: int | None = Field(None, ge=1, le=3)
    denoise: float | None = Field(None, ge=0.0, le=1.0)   # débruitage du fond (0 = coupé)
    detail: float | None = Field(None, ge=0.0, le=1.0)    # finesse des détails (0 = coupé)


@router.post("/color")
async def color(body: ColorBody, request: Request) -> JSONResponse:
    """Couleur d'affichage du stack (aperçu + PNG ; FITS brut) — ré-affiche aussitôt."""
    params = await asyncio.to_thread(_controller(request).set_color, **body.model_dump())
    return JSONResponse({"color": params})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.stop()
    await asyncio.to_thread(request.app.state.camera.set_raw_only, "live", False)
    resume_preview(request.app)
    return JSONResponse({"stopped": True})


class SaveBody(BaseModel):
    formats: list[Literal["png", "fits"]] = Field(default_factory=lambda: ["png", "fits"], min_length=1)


@router.post("/save")
async def save(request: Request, body: SaveBody | None = None) -> JSONResponse:
    try:
        # FITS : plate solving (quelques secondes) hors de la boucle d'événements
        return JSONResponse({"saved": await asyncio.to_thread(_controller(request).save, tuple((body or SaveBody()).formats))})
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    return JSONResponse(_controller(request).status())


@router.get("/stack.jpg")
async def stack_jpg(request: Request) -> Response:
    jpeg = _controller(request).last_jpeg
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

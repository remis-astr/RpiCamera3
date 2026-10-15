"""Routes du mode Live Stack — pilotage live/rejeu + affichage du stack."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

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
    alignment_mode: str = AlignmentMode.ROTATION   # translation | rotation | affine
    stacking_method: str = "mean"                  # mean | kappa_sigma
    min_stars: int = Field(10, ge=1, le=200)


class ReplayBody(StartBody):
    rel: str
    bl_scale: float = 1.0


def _apply(ctrl: LiveStackController, body: StartBody) -> None:
    cfg = LiveStackConfig(alignment_mode=body.alignment_mode, stacking_method=body.stacking_method)
    cfg.quality.min_stars = body.min_stars
    ctrl.config = cfg
    from backend.modes.live_stack.engine import LiveStackEngine
    ctrl.engine = LiveStackEngine(cfg, bl_scale=ctrl.bl_scale)


@router.post("/live")
async def start_live(body: StartBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    _apply(ctrl, body)
    pause_preview(request.app)
    ctrl.start_live(request.app.state.camera)
    return JSONResponse({"started": "live"})


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    path = request.app.state.storage.resolve(body.rel)
    if path is None:
        return JSONResponse({"error": "fichier/dossier introuvable"}, status_code=404)
    _apply(ctrl, body)
    ctrl.bl_scale = body.bl_scale
    ctrl.start_replay(str(path), bl_scale=body.bl_scale)
    return JSONResponse({"started": "replay", "source": path.name})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.stop()
    resume_preview(request.app)
    return JSONResponse({"stopped": True})


@router.post("/save")
async def save(request: Request) -> JSONResponse:
    try:
        return JSONResponse({"saved": _controller(request).save()})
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

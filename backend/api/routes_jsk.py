"""Routes du mode JSK Live — HDR single-frame + débruitage."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.idle_watchdog import mark_seen
from backend.api.routes_files import resolve_ref
from backend.api.modes_memory import release_others
from backend.api.routes_preview import pause_preview, resume_preview
from backend.modes.jsk_live.controller import JSKController

router = APIRouter(prefix="/api/jsk")


def _controller(request: Request) -> JSKController:
    ctrl = getattr(request.app.state, "jsk", None)
    if ctrl is None:
        ctrl = JSKController(request.app.state.storage)
        request.app.state.jsk = ctrl
    return ctrl


class JSKParams(BaseModel):
    stack_count: int = Field(1, ge=1, le=11)       # 11 = cumulatif ∞
    hdr_method: int = Field(1, ge=0, le=3)         # 0=OFF 1=Median 2=Mean 3=Mertens
    hdr_bits_clip: int = Field(2, ge=0, le=3)
    denoise_type: int = Field(0, ge=0, le=4)       # 0=OFF..4=Guided
    denoise_strength: int = Field(5, ge=1, le=10)
    # Couleur/contraste par LUT (None = inchangé)
    color_enabled: bool | None = None
    r_gain: float | None = Field(None, ge=0.5, le=2.0)
    g_gain: float | None = Field(None, ge=0.5, le=2.0)
    b_gain: float | None = Field(None, ge=0.5, le=2.0)
    contrast: float | None = Field(None, ge=0.5, le=2.0)


class LiveBody(JSKParams):
    fps: float = 25.0
    record: bool = True        # False = aperçu seul (régler en voyant l'effet)


class RecordBody(BaseModel):
    on: bool


class SaveBody(BaseModel):
    formats: list[Literal["png", "fits"]] = Field(default_factory=lambda: ["png", "fits"], min_length=1)


class ReplayBody(JSKParams):
    rel: str
    fps: float = 25.0


@router.post("/config")
async def config(body: JSKParams, request: Request) -> JSONResponse:
    _controller(request).configure(**body.model_dump())
    return JSONResponse({"ok": True})


@router.post("/live")
async def start_live(body: LiveBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "jsk")
    ctrl.configure(**{k: v for k, v in body.model_dump().items() if k not in ("fps", "record")})
    pause_preview(request.app)
    mark_seen(request.app, "jsk")
    ctrl.start_live(request.app.state.camera, fps=body.fps, record=body.record)
    return JSONResponse({"started": "live", "recording": body.record})


@router.post("/record")
async def record(body: RecordBody, request: Request) -> JSONResponse:
    """Démarre/arrête l'enregistrement MP4 pendant le live, sans l'interrompre."""
    ctrl = _controller(request)
    if ctrl.mode != "live":
        return JSONResponse({"error": "pas de live en cours"}, status_code=409)
    ctrl.set_recording(body.on)
    return JSONResponse({"recording": body.on})


@router.post("/save")
async def save(body: SaveBody, request: Request) -> JSONResponse:
    try:
        return JSONResponse({"saved": _controller(request).save(tuple(body.formats))})
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "jsk")
    path = resolve_ref(request.app, body.rel)
    if path is None or path.suffix.lower() != ".ser":
        return JSONResponse({"error": "SER introuvable"}, status_code=404)
    ctrl.configure(**{k: v for k, v in body.model_dump().items() if k not in ("rel", "fps")})
    ctrl.start_replay(str(path), fps=body.fps)
    return JSONResponse({"started": "replay", "file": path.name})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.stop()
    resume_preview(request.app)
    return JSONResponse({"stopped": True, "out": _controller(request).status().get("out")})


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    mark_seen(request.app, "jsk")
    return JSONResponse(_controller(request).status())


@router.get("/image.jpg")
async def image_jpg(request: Request) -> Response:
    jpeg = _controller(request).last_jpeg
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

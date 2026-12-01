"""Routes du mode JSK Live — HDR single-frame + débruitage."""
from __future__ import annotations

import asyncio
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
        from backend.api.routes_sky import get_cal
        cal = get_cal(request.app)
        if cal:   # résolution déjà faite (Capture, ou relue sur le disque)
            ctrl.set_sky(cal)
    return ctrl


class JSKParams(BaseModel):
    accum_mode: Literal["window", "cumul"] = "window"
    stack_count: int = Field(1, ge=1, le=20)       # fenêtre glissante
    ema_enabled: bool = False                      # traînées : EMA sur l'empilement
    ema_alpha: float = Field(0.2, ge=0.01, le=0.9)  # EMA : poids de la nouvelle image
    hdr_levels: int = Field(3, ge=1, le=8)         # 1 = linéaire ; niveaux à 1 IL d'écart
    hdr_weights: list[int] | None = Field(None, max_length=8)   # 0-100 par niveau
    bg_offset: float | None = Field(None, ge=0, le=20000)       # fond en plus du noir, ADU16
    denoise_type: int = Field(0, ge=0, le=2)       # 0=OFF 1=médiane 3×3 2=gaussien
    denoise_strength: int = Field(2, ge=1, le=3)   # gaussien : noyau 3, 5, 7
    # Couleur/contraste par LUT (None = inchangé)
    color_enabled: bool | None = None
    r_gain: float | None = Field(None, ge=0.5, le=2.0)
    g_gain: float | None = Field(None, ge=0.5, le=2.0)
    b_gain: float | None = Field(None, ge=0.5, le=2.0)
    contrast: float | None = Field(None, ge=0.5, le=2.0)
    timestamp: bool | None = None   # date/heure incrustées dans le MP4
    sky_mp4: bool | None = None     # ciel résolu incrusté dans le MP4


class LiveBody(JSKParams):
    fps: float = 25.0
    record: bool = True        # False = aperçu seul (régler en voyant l'effet)


class RecordBody(BaseModel):
    on: bool


class SkySolveBody(BaseModel):
    wide: bool = True


@router.post("/solve")
async def solve_sky(body: SkySolveBody, request: Request) -> JSONResponse:
    """Résout l'empilement JSK affiché (sans nouvelle pose) ; la résolution
    devient celle de Capture aussi (même caméra fixe)."""
    from backend.api.routes_sky import _summary, set_cal
    from backend.astrometry import skyshot
    ctrl = _controller(request)
    try:
        cal = await asyncio.to_thread(ctrl.solve_sky, body.wide)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except skyshot.SolverUnavailable as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    if not cal:
        return JSONResponse({"solved": False, "message": "ciel non résolu : empiler plus d'images, "
                             "vérifier la mise au point" + ("" if body.wide else ", ou cocher « grand angle »")})
    cal["raw_mode"] = request.app.state.camera.current_raw_mode.name if ctrl.mode == "live" else None
    await asyncio.to_thread(set_cal, request.app, cal)
    return JSONResponse(_summary(cal, False))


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
        # FITS : plate solving (quelques secondes) hors de la boucle d'événements
        return JSONResponse({"saved": await asyncio.to_thread(_controller(request).save, tuple(body.formats))})
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "jsk")
    path = resolve_ref(request.app, body.rel)
    from backend.modes.live_stack.controller import POSE_EXTS, pose_files
    ok = path is not None and (path.suffix.lower() == ".ser" or path.suffix.lower() in POSE_EXTS
                               or (path.is_dir() and pose_files(path)))
    if not ok:
        return JSONResponse({"error": "SER ou série de poses FITS/DNG introuvable"}, status_code=404)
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
    jpeg = await asyncio.get_event_loop().run_in_executor(None, _controller(request).jpeg)
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

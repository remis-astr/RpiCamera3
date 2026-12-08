"""Routes du mode Lucky Stack — pilotage live/rejeu + affichage du stack."""
from __future__ import annotations

import asyncio

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.routes_files import resolve_ref
from backend.api.modes_memory import release_others
from backend.api.routes_live import StretchBody
from backend.api.routes_preview import pause_preview, resume_preview
from backend.modes.lucky_stack.controller import LuckyStackController

router = APIRouter(prefix="/api/lucky")


def _controller(request: Request) -> LuckyStackController:
    ctrl = getattr(request.app.state, "lucky", None)
    if ctrl is None:
        ctrl = LuckyStackController(request.app.state.storage)
        request.app.state.lucky = ctrl
    return ctrl


class StackMethod(BaseModel):
    # élite : pool des N meilleures de la session ; cumul : lots de N images
    # dont on garde keep_percent %, ajoutés jusqu'à l'arrêt (voir engine.py)
    cumulative: bool = False
    keep_percent: float = Field(20.0, ge=1.0, le=100.0)
    align: bool = True                     # False : images empilées sans recalage
    # recentrage avant les AP : auto, planète entière (barycentre), surface
    # (Lune/Soleil en gros plan, corrélation de phase) — comme Multicam
    target: Literal["auto", "disc", "surface"] = "auto"


class StartLiveBody(StackMethod):
    buffer_size: int = Field(50, ge=5, le=500)
    search_radius: int = Field(8, ge=4, le=64)   # autour de la dérive (déjà compensée)
    patch_size: int = Field(20, ge=8, le=64)     # taille des zones d'alignement (px demi-rés.)
    restack_interval_s: float = Field(5.0, gt=0)
    record_ser: bool = False               # enregistre aussi la session en SER
    track: bool = False                    # la fenêtre du capteur suit la planète


class ReplayBody(StackMethod):
    rel: str                                 # chemin relatif (galerie) du SER
    bl_scale: float = 1.0                    # 1.0 = SER externe non décalé ; 16.0 = capteur
    buffer_size: int = Field(50, ge=5, le=500)
    search_radius: int = Field(8, ge=4, le=64)   # autour de la dérive (déjà compensée)
    patch_size: int = Field(20, ge=8, le=64)     # taille des zones d'alignement (px demi-rés.)


class TargetBody(BaseModel):
    target: Literal["auto", "disc", "surface"]


@router.post("/target")
async def target(body: TargetBody, request: Request) -> JSONResponse:
    """Cible, applicable pendant le live (stack suivant)."""
    return JSONResponse({"target": _controller(request).set_target(body.target)})


class TrackBody(BaseModel):
    enabled: bool


@router.post("/track")
async def track(body: TrackBody, request: Request) -> JSONResponse:
    """Suivi de la planète par la fenêtre crop du capteur (live, déplacement
    en plein flux), activable pendant le live."""
    return JSONResponse(_controller(request).set_track(body.enabled))


class PoolBody(BaseModel):
    buffer_size: int = Field(..., ge=5, le=500)
    keep_percent: float | None = Field(None, ge=1.0, le=100.0)


@router.post("/pool")
async def pool(body: PoolBody, request: Request) -> JSONResponse:
    """Taille du pool (élite) ou du lot (cumul), applicable pendant le live."""
    return JSONResponse(_controller(request).set_pool(body.buffer_size, body.keep_percent))


class WaveletsBody(BaseModel):
    amounts: list[float] | None = Field(None, min_length=1, max_length=4)
    denoise: float | None = Field(None, ge=0.0, le=3.0)


@router.post("/wavelets")
async def wavelets(body: WaveletsBody, request: Request) -> JSONResponse:
    """Ondelettes à trous (aperçu + PNG) — ré-affiche aussitôt le dernier stack."""
    if body.amounts and any(not 0.0 <= a <= 10.0 for a in body.amounts):
        return JSONResponse({"error": "gains d'ondelettes entre 0 et 10"}, status_code=422)
    return JSONResponse(_controller(request).set_wavelets(body.amounts, body.denoise))


class ColorBody(BaseModel):
    saturation: float | None = Field(None, ge=0.0, le=3.0)
    clahe_clip: float | None = Field(None, ge=0.0, le=8.0)      # 0 = désactivé
    clahe_tiles: int | None = Field(None, ge=2, le=32)


class WBBody(BaseModel):
    r: float | None = Field(None, ge=0.25, le=4.0)    # gain rouge (manuel)
    b: float | None = Field(None, ge=0.25, le=4.0)    # gain bleu (manuel)
    auto: bool | None = None                           # auto à chaque stack
    once: bool = False                                 # calcul auto ponctuel


@router.post("/wb")
async def wb(body: WBBody, request: Request) -> JSONResponse:
    """Balance des blancs du stack (aperçu + PNG, FITS brut)."""
    return JSONResponse(_controller(request).set_wb(**body.model_dump()))


@router.post("/color")
async def color(body: ColorBody, request: Request) -> JSONResponse:
    """Saturation et CLAHE (aperçu + PNG, FITS brut) — ré-affiche aussitôt."""
    return JSONResponse(_controller(request).set_color(**body.model_dump()))


@router.post("/stretch")
async def stretch(body: StretchBody, request: Request) -> JSONResponse:
    """Étirement d'affichage du stack (aperçu + PNG) — ré-affiche aussitôt."""
    return JSONResponse({"stretch": _controller(request).set_stretch(**body.model_dump())})


@router.post("/live")
async def start_live(body: StartLiveBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "lucky")
    ctrl._engine_kwargs.update(buffer_size=body.buffer_size, search_radius=body.search_radius,
                               patch_size=body.patch_size,
                               cumulative=body.cumulative, keep_percent=body.keep_percent,
                               align_enabled=body.align, target=body.target)
    from backend.modes.lucky_stack.engine import LuckyStackRawEngine
    ctrl.engine = LuckyStackRawEngine(**ctrl._engine_kwargs)
    pause_preview(request.app)   # libère la caméra pour la capture Lucky continue
    camera = request.app.state.camera
    await asyncio.to_thread(camera.set_raw_only, "lucky", True)   # aperçu du stack à la place
    try:
        ctrl.start_live(camera, body.restack_interval_s, body.record_ser, body.track)
    except Exception:
        await asyncio.to_thread(camera.set_raw_only, "lucky", False)
        resume_preview(request.app)
        raise
    return JSONResponse({"started": "live", "record_ser": body.record_ser})


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request) -> JSONResponse:
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "déjà actif"}, status_code=409)
    release_others(request.app, "lucky")
    path = resolve_ref(request.app, body.rel)
    if path is None or path.suffix.lower() != ".ser":
        return JSONResponse({"error": "fichier SER introuvable"}, status_code=404)
    ctrl._engine_kwargs.update(buffer_size=body.buffer_size, search_radius=body.search_radius,
                               patch_size=body.patch_size,
                               cumulative=body.cumulative, keep_percent=body.keep_percent,
                               align_enabled=body.align, target=body.target)
    from backend.modes.lucky_stack.engine import LuckyStackRawEngine
    ctrl.engine = LuckyStackRawEngine(**ctrl._engine_kwargs)
    ctrl.start_replay(str(path), bl_scale=body.bl_scale)
    return JSONResponse({"started": "replay", "file": path.name})


@router.post("/stop")
async def stop(request: Request) -> JSONResponse:
    ctrl = _controller(request)
    ctrl.stop()
    await asyncio.to_thread(request.app.state.camera.set_raw_only, "lucky", False)
    resume_preview(request.app)   # rend la caméra à la preview
    return JSONResponse({"stopped": True})


class SaveBody(BaseModel):
    formats: list[Literal["png", "fits"]] = Field(default_factory=lambda: ["png", "fits"], min_length=1)


@router.post("/save")
async def save(request: Request, body: SaveBody | None = None) -> JSONResponse:
    ctrl = _controller(request)
    try:
        return JSONResponse({"saved": ctrl.save(tuple((body or SaveBody()).formats))})
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.get("/status")
async def status(request: Request) -> JSONResponse:
    return JSONResponse(_controller(request).status())


@router.get("/stack.jpg")
async def stack_jpg(request: Request) -> Response:
    """Dernier stack étiré pour affichage (JPEG)."""
    jpeg = _controller(request).last_jpeg
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

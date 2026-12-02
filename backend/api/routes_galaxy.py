"""Routes du mode Galaxy — empilement caméra propre, suivi du stack Live, ou fichier."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from backend.api.routes_files import resolve_ref
from backend.api.modes_memory import release_others
from backend.api.routes_control import _camera_user
from backend.api.routes_live import ColorBody, StretchBody
from backend.api.routes_preview import pause_preview, resume_preview
from backend.modes.live_stack.config import AlignmentMode, LiveStackConfig
from backend.modes.galaxy.controller import GalaxyController

router = APIRouter(prefix="/api/galaxy")

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".fits", ".fit"}


def _controller(request: Request) -> GalaxyController:
    ctrl = getattr(request.app.state, "galaxy", None)
    if ctrl is None:
        app = request.app
        ctrl = GalaxyController(app.state.storage)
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


class CameraBody(BaseModel):
    engine: Literal["rpicamera3", "multicam"] = "rpicamera3"   # multicam = DSO de Multicam sous Node
    alignment_mode: Literal["none", "translation", "rotation", "affine"] = AlignmentMode.ROTATION
    stacking_method: Literal["mean", "kappa_sigma", "winsorized"] = "mean"
    stacking_kappa: float = Field(2.5, ge=1.0, le=5.0)
    min_stars: int = Field(10, ge=1, le=200)
    star_sigma: float = Field(5.0, ge=2.0, le=20.0)


class CameraStartBody(CameraBody):
    save_raw: bool = False          # poses brutes en FITS dans poses/<objet>_<date>/
    object_name: str = Field("", max_length=80)


@router.post("/camera/start")
async def camera_start(body: CameraStartBody, request: Request) -> JSONResponse:
    """Empilement propre à Galaxy, indépendant de l'onglet Live Stack."""
    app = request.app
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "empilement Galaxy déjà actif"}, status_code=409)
    if getattr(app.state, "camera_error", None):
        return JSONResponse({"error": "caméra indisponible"}, status_code=503)
    user = _camera_user(request) or ("page Multicam" if app.state.raw_clients > 0 else None)
    if user:
        return JSONResponse({"error": f"caméra occupée ({user}) : l'arrêter d'abord"}, status_code=409)
    release_others(app, "galaxy")
    cfg = LiveStackConfig(alignment_mode=body.alignment_mode, stacking_method=body.stacking_method,
                          stacking_kappa=body.stacking_kappa)
    cfg.quality.min_stars = body.min_stars
    cfg.quality.star_detection_sigma = body.star_sigma
    pause_preview(app)
    await asyncio.to_thread(app.state.camera.set_raw_only, "galaxy", True)   # aperçu de l'empilement à la place
    try:
        ctrl.start_camera(app.state.camera, cfg, body.engine, body.save_raw, body.object_name)
    except Exception as exc:
        await asyncio.to_thread(app.state.camera.set_raw_only, "galaxy", False)
        resume_preview(app)
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"started": "camera"})


class ReplayBody(CameraBody):
    rel: str
    bl_scale: float = 1.0


@router.post("/replay")
async def replay(body: ReplayBody, request: Request) -> JSONResponse:
    """Rejeu dans l'empilement propre à Galaxy : dossier de poses DNG/FITS
    (ou une pose de ce dossier) ou vidéo SER — sans caméra ni Live Stack."""
    app = request.app
    ctrl = _controller(request)
    if ctrl.mode:
        return JSONResponse({"error": "empilement Galaxy déjà actif"}, status_code=409)
    path = resolve_ref(app, body.rel)
    if path is None:
        return JSONResponse({"error": "fichier/dossier introuvable"}, status_code=404)
    release_others(app, "galaxy")
    cfg = LiveStackConfig(alignment_mode=body.alignment_mode, stacking_method=body.stacking_method,
                          stacking_kappa=body.stacking_kappa)
    cfg.quality.min_stars = body.min_stars
    cfg.quality.star_detection_sigma = body.star_sigma
    try:
        await asyncio.to_thread(ctrl.start_replay, path, cfg, body.engine, body.bl_scale)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"started": "replay", "source": path.name})


@router.post("/camera/stop")
async def camera_stop(request: Request) -> JSONResponse:
    """Arrête l'empilement propre, caméra ou rejeu."""
    ctrl = _controller(request)
    if ctrl.mode is None and ctrl.source not in ("camera", "replay"):
        return JSONResponse({"stopped": False})
    # stop() attend la fin de la pose (jusqu'à 10 s) : hors boucle asyncio
    await asyncio.to_thread(ctrl.stop_camera)
    if ctrl.source != "camera":
        return JSONResponse({"stopped": True})
    await asyncio.to_thread(request.app.state.camera.set_raw_only, "galaxy", False)
    if _camera_user(request) is None and request.app.state.raw_clients == 0:
        resume_preview(request.app)
    return JSONResponse({"stopped": True})


@router.post("/stretch")
async def stretch(body: StretchBody, request: Request) -> JSONResponse:
    """Étirement de l'empilement propre (avant filtre)."""
    return JSONResponse({"stretch": _controller(request).set_stretch(**body.model_dump())})


@router.post("/color")
async def color(body: ColorBody, request: Request) -> JSONResponse:
    """Couleur de l'empilement caméra Galaxy et des FITS chargés."""
    return JSONResponse({"color": _controller(request).set_color(**body.model_dump())})


@router.post("/source/file")
async def source_file(body: FileBody, request: Request) -> JSONResponse:
    if _controller(request).mode:
        return JSONResponse({"error": "empilement Galaxy en cours : l'arrêter d'abord"}, status_code=409)
    path = resolve_ref(request.app, body.rel)
    if path is None or path.suffix.lower() not in _IMAGE_EXTS:
        return JSONResponse({"error": "image introuvable"}, status_code=404)
    try:
        _controller(request).use_file(path)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"source": "file", "file": path.name})


class SaveBody(BaseModel):
    formats: list[Literal["png", "fits"]] = Field(default_factory=lambda: ["png"], min_length=1)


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


@router.get("/stack.jpg")   # nom attendu par le panneau d'étirement commun
@router.get("/image.jpg")
async def image_jpg(request: Request, before: int = 0) -> Response:
    ctrl = _controller(request)
    jpeg = ctrl.before_jpeg if before else ctrl.after_jpeg
    if jpeg is None:
        return Response(status_code=404)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

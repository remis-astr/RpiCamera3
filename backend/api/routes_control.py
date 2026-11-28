"""Réglages fins des paramètres de capture.

Gain réglable au dixième, balance des blancs au centième (demandes
explicites : les anciens pas entiers de Rpicamera2 étaient trop grossiers
pour l'ajustement fin en ciel profond, puis le dixième pour la couleur). Tout passe par des float, validés à une décimale par
Pydantic plutôt que silencieusement arrondis par l'appelant.

Mode capteur et position du crop relancent le flux caméra : refusés tant
qu'un enregistrement ou un mode de traitement (Lucky, Live, JSK) l'utilise.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.api.routes_recording import _busy as _recording_busy

router = APIRouter(prefix="/api/control")


class GainRequest(BaseModel):
    gain: float = Field(..., ge=0.0, multiple_of=0.1)


class ExposureRequest(BaseModel):
    exposure_us: int = Field(..., ge=0)


class WBRequest(BaseModel):
    red: float = Field(..., ge=0.1, le=8.0, multiple_of=0.01)
    blue: float = Field(..., ge=0.1, le=8.0, multiple_of=0.01)


class ModeRequest(BaseModel):
    name: str


class CropRequest(BaseModel):
    x: int                        # décalage depuis le centre, px natifs
    y: int
    mode: str | None = None       # mode crop à prendre (défaut : le courant)


class RoiRequest(BaseModel):
    x: int                        # centre : décalage depuis le centre, px natifs
    y: int
    width: int                    # taille voulue, alignée par le driver
    height: int


class CropFastRequest(BaseModel):
    enabled: bool


class HdrRequest(BaseModel):
    enabled: bool


class IspRequest(BaseModel):
    contrast: float | None = Field(None, ge=0.0, le=32.0)
    sharpness: float | None = Field(None, ge=0.0, le=16.0)
    saturation: float | None = Field(None, ge=0.0, le=32.0)
    brightness: float | None = Field(None, ge=-1.0, le=1.0)
    noise_reduction: int | None = Field(None, ge=0, le=3)   # 0 aucune, 1 rapide, 2 haute qualité, 3 minimale


class OrientationRequest(BaseModel):
    orientation: int = Field(..., ge=0, le=3)   # 0 normale, 1 miroir G-D, 2 miroir H-B, 3 = 180°


def _camera_user(request: Request) -> str | None:
    """Qui utilise le flux caméra en ce moment (None = libre)."""
    if _recording_busy(request):
        return "enregistrement"
    for attr, name in (("lucky", "Lucky"), ("livestack", "Live"), ("jsk", "JSK"), ("galaxy", "Galaxy")):
        ctrl = getattr(request.app.state, attr, None)
        if ctrl is not None and ctrl.mode == "live":
            return name
    return None


@router.post("/gain")
async def set_gain(body: GainRequest, request: Request) -> dict:
    camera = request.app.state.camera
    camera.set_gain(body.gain)
    return {"gain": body.gain}


@router.post("/exposure")
async def set_exposure(body: ExposureRequest, request: Request) -> dict:
    camera = request.app.state.camera
    camera.set_exposure_us(body.exposure_us)
    return {"exposure_us": body.exposure_us}


@router.post("/wb")
async def set_wb(body: WBRequest, request: Request) -> dict:
    """Gains rouge/bleu de l'ISP : aperçu, PNG, MP4. Le RAW (FITS, SER,
    empilements) n'en dépend pas."""
    camera = request.app.state.camera
    camera.set_wb(body.red, body.blue)
    return {"wb_red": camera.wb_red, "wb_blue": camera.wb_blue}


@router.post("/isp")
async def set_isp(body: IspRequest, request: Request) -> dict:
    """Réglages ISP (aperçu, PNG, MP4, JPEG AllSky ; pas le RAW)."""
    return {"isp": request.app.state.camera.set_isp(**body.model_dump())}


@router.get("/status")
async def status(request: Request) -> dict:
    return request.app.state.camera.status()


@router.post("/mode")
async def set_mode(body: ModeRequest, request: Request) -> JSONResponse:
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    try:
        await asyncio.get_event_loop().run_in_executor(None, camera.set_mode, body.name)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(camera.status())


@router.post("/crop")
async def set_crop(body: CropRequest, request: Request) -> JSONResponse:
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    try:
        await asyncio.get_event_loop().run_in_executor(None, camera.set_crop, body.x, body.y, body.mode)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(camera.status())


@router.post("/roi")
async def set_roi(body: RoiRequest, request: Request) -> JSONResponse:
    """Fenêtre crop de taille libre : la caméra est rouverte (~1-2 s)."""
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    try:
        await asyncio.get_event_loop().run_in_executor(
            None, camera.set_roi, body.x, body.y, body.width, body.height)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(camera.status())


@router.post("/crop_fast")
async def set_crop_fast(body: CropFastRequest, request: Request) -> JSONResponse:
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    try:
        await asyncio.get_event_loop().run_in_executor(None, camera.set_crop_fast, body.enabled)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(camera.status())


@router.post("/orientation")
async def set_orientation(body: OrientationRequest, request: Request) -> JSONResponse:
    """Orientation de l'image, faite par le capteur (relance du flux)."""
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    await asyncio.get_event_loop().run_in_executor(None, camera.set_orientation, body.orientation)
    return JSONResponse(camera.status())


@router.post("/hdr")
async def set_hdr(body: HdrRequest, request: Request) -> JSONResponse:
    """ClearHDR du capteur (plein champ) : la caméra est rouverte (~1-2 s)."""
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"caméra utilisée ({user})"}, status_code=409)
    camera = request.app.state.camera
    try:
        await asyncio.get_event_loop().run_in_executor(None, camera.set_hdr, body.enabled)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(camera.status())

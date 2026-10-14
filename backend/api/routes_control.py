"""Réglages fins des paramètres de capture.

Gain et balance RVB réglables au dixième (demande explicite : les anciens
pas entiers de Rpicamera2 étaient trop grossiers pour l'ajustement fin en
ciel profond). Tout passe par des float, validés à une décimale par
Pydantic plutôt que silencieusement arrondis par l'appelant.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/control")


class GainRequest(BaseModel):
    gain: float = Field(..., ge=0.0, multiple_of=0.1)


class ExposureRequest(BaseModel):
    exposure_us: int = Field(..., ge=0)


class RGBBalanceRequest(BaseModel):
    r: float = Field(..., ge=0.0, multiple_of=0.1)
    g: float = Field(..., ge=0.0, multiple_of=0.1)
    b: float = Field(..., ge=0.0, multiple_of=0.1)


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


@router.post("/rgb-balance")
async def set_rgb_balance(body: RGBBalanceRequest, request: Request) -> dict:
    # La balance RVB au dixième est consommée par les pipelines Halide de
    # debayer/stretch (modes/*), pas par picamera2 directement — stockée en
    # état partagé, chaque mode la lit à son prochain cycle de traitement.
    request.app.state.rgb_balance = (body.r, body.g, body.b)
    return {"rgb_balance": request.app.state.rgb_balance}

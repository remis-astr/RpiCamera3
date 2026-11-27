"""Intégration de l'appareil MiniCam secondaire.

Le MiniCam (Pi Zero sous Minicam = Multicam + IMU) est un appareil AUTONOME
avec sa propre UI web complète (finder/AstroHopper/GoTo/plate-solving).
Rpicamera3 ne réimplémente pas tout ça ; il :
  - relaie le flux finder du MiniCam inline (son /preview_frame.jpg) pour le
    pointage, sans quitter l'interface de la caméra principale,
  - renvoie vers l'UI complète du MiniCam (son AP WiFi) pour le reste.

Relais par polling d'images uniques (urllib stdlib) plutôt que proxy de flux
MJPEG : pas de dépendance supplémentaire, et quelques fps suffisent pour un
finder de pointage. Le contrat /guide/frame (que Rpicamera3 expose aussi)
reste disponible côté MiniCam pour un usage guidage/solving.
"""
from __future__ import annotations

import urllib.request

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter(prefix="/api/minicam")

_TIMEOUT = 4.0


def _base_url(request: Request) -> str | None:
    addr = (request.app.state.minicam_address or "").strip()
    if not addr:
        return None
    if not addr.startswith("http"):
        addr = "http://" + addr
    return addr.rstrip("/")


@router.get("/info")
async def minicam_info(request: Request) -> JSONResponse:
    """Adresse du MiniCam + URL de son UI complète (pour le bouton d'accès)."""
    return JSONResponse({
        "configured": bool((request.app.state.minicam_address or "").strip()),
        "address": request.app.state.minicam_address,
        "ui_url": request.app.state.minicam_ui_url,
    })


@router.get("/finder_frame.jpg")
async def finder_frame(request: Request) -> Response:
    """Dernière frame de preview du MiniCam, relayée pour affichage inline.
    Le navigateur poll cette route (le polling côté client évite un proxy de
    flux MJPEG et ses soucis cross-origin)."""
    base = _base_url(request)
    frame_path = request.app.state.minicam_frame_path or "/preview_frame.jpg"
    if base is None:
        # pas d'adresse : chercheur = caméra guide derrière le M8S (Polar)
        import asyncio

        from backend.api.routes_m8s import guide_cam_base_sync
        base, frame_path = await asyncio.to_thread(guide_cam_base_sync, request.app), "/preview_frame.jpg"
        if base is None:
            return Response(status_code=503, content=b"MiniCam non configure, M8S injoignable")
    try:
        with urllib.request.urlopen(base + frame_path, timeout=_TIMEOUT) as resp:
            data = resp.read()
    except Exception as exc:  # MiniCam éteint / hors réseau
        return Response(status_code=502, content=f"MiniCam injoignable: {exc}".encode())
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})

"""Quitter l'application depuis l'écran du Pi (bouton Quitter).

Chromium y tourne en kiosk, sans bouton de fermeture. Deux sorties :
  - « ui »  : ferme la fenêtre ; serveur et captures continuent ;
  - « all » : arrête tout le service — refusé pendant une capture, pour ne
    pas couper un enregistrement ou un empilement.
Réservé à l'écran local : un appareil distant ne peut pas éteindre le Pi.
"""
from __future__ import annotations

import os
import signal
import subprocess
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.api.routes_control import _camera_user
from backend.api.routes_network import _is_local

router = APIRouter(prefix="/api/app")

SERVICE = "rpicamera3.service"
KIOSK_PATTERN = r"user-data-dir=.*/\.config/rpicamera3-kiosk"   # profil de open_ui.sh


def _busy(request: Request) -> str | None:
    user = _camera_user(request)
    if user:
        return user
    st = request.app.state
    for attr, name in (("lucky", "Lucky"), ("livestack", "Live"), ("jsk", "JSK"), ("galaxy", "Galaxy")):
        if getattr(getattr(st, attr, None), "mode", None):
            return name
    return "page Multicam distante" if st.raw_clients > 0 else None


def _close_ui() -> None:
    subprocess.run(["pkill", "-TERM", "-f", "--", KIOSK_PATTERN], check=False)


def _stop_all() -> None:
    _close_ui()
    active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", SERVICE], check=False)
    if active.returncode == 0:
        subprocess.run(["systemctl", "--user", "--no-block", "stop", SERVICE], check=False)
    else:   # lancé à la main
        os.kill(os.getpid(), signal.SIGTERM)


class QuitBody(BaseModel):
    scope: Literal["ui", "all"]


@router.get("/busy")
async def busy(request: Request) -> JSONResponse:
    return JSONResponse({"busy": _busy(request)})


@router.post("/quit")
async def quit_app(body: QuitBody, request: Request, tasks: BackgroundTasks) -> JSONResponse:
    if not _is_local(request):
        return JSONResponse({"error": "réservé à l'écran du Pi"}, status_code=403)
    if body.scope == "all":
        user = _busy(request)
        if user:
            return JSONResponse({"error": f"{user} en cours : l'arrêter d'abord"}, status_code=409)
    tasks.add_task(_close_ui if body.scope == "ui" else _stop_all)   # après la réponse
    return JSONResponse({"quitting": body.scope})

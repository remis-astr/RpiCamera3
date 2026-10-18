from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response

router = APIRouter()

WEB_DIR = Path(__file__).resolve().parent.parent.parent / "web"


@router.get("/")
async def index(request: Request) -> FileResponse:
    response = FileResponse(WEB_DIR / "index.html")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/ca.crt")
async def ca_certificate(request: Request) -> Response:
    """Autorité HTTPS à installer une fois sur chaque appareil (pages
    Multicam en HTTPS → WebGPU). Voir tools/rpicamera3-tls-setup."""
    from backend.config import load_config

    ca = Path(load_config()["api"].get("tls_dir", "/etc/rpicamera3/tls")) / "ca.crt"
    if not ca.is_file():
        return Response("Pas d'autorité HTTPS : lancer tools/rpicamera3-tls-setup", status_code=404)
    return FileResponse(ca, media_type="application/x-x509-ca-cert", filename="rpicamera3-ca.crt")

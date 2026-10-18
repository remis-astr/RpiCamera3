"""Galerie — énumération et accès aux fichiers du stockage local pour l'UI.

S'appuie entièrement sur backend/storage.py (seule source des chemins). Les
chemins renvoyés par /list sont relatifs à la base et re-résolus en sécurité
par Storage.resolve() avant toute lecture (l'UI envoie des chemins).
"""
from __future__ import annotations

import mimetypes

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

router = APIRouter(prefix="/api/gallery")


@router.get("/list/{category}")
async def list_category(category: str, request: Request) -> JSONResponse:
    """category ∈ {photos, videos, lucky, live, galaxy}."""
    try:
        items = request.app.state.storage.list_items(category)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"category": category, "items": items})


@router.get("/sessions/{kind}")
async def list_sessions(kind: str, request: Request) -> JSONResponse:
    """kind ∈ {timelapse, allsky}."""
    if kind not in ("timelapse", "allsky"):
        return JSONResponse({"error": "kind doit être timelapse ou allsky"}, status_code=400)
    return JSONResponse({"kind": kind, "sessions": request.app.state.storage.list_sessions(kind)})


@router.get("/file")
async def get_file(rel: str, request: Request) -> Response:
    """Télécharge/affiche un fichier par son chemin relatif (depuis /list)."""
    path = request.app.state.storage.resolve(rel)
    if path is None:
        return Response(status_code=404)
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media)


@router.get("/disk")
async def disk_usage(request: Request) -> JSONResponse:
    import shutil

    base = request.app.state.storage.base
    base.mkdir(parents=True, exist_ok=True)
    u = shutil.disk_usage(base)
    return JSONResponse({
        "total_gb": round(u.total / 1e9, 1),
        "free_gb": round(u.free / 1e9, 1),
        "used_pct": round(u.used / u.total * 100),
    })

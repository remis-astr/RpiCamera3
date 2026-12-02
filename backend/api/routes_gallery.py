"""Galerie — énumération et accès aux fichiers du stockage local pour l'UI.

S'appuie entièrement sur backend/storage.py (seule source des chemins). Les
chemins renvoyés par /list sont relatifs à la base et re-résolus en sécurité
par Storage.resolve() avant toute lecture (l'UI envoie des chemins).
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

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


# ── Poses brutes (Live Stack / Galaxy) : une entrée par séquence ─────────
def _recording_dirs(app) -> set[Path]:
    """Dossiers de poses en cours d'écriture (empilement caméra actif)."""
    out = set()
    for ctrl in (getattr(app.state, "livestack", None),
                 getattr(getattr(app.state, "galaxy", None), "stack", None)):
        rec = getattr(ctrl, "raw_rec", None)
        if rec is not None and getattr(ctrl, "mode", None) in ("live", "stopping"):
            out.add(rec.dir.resolve())
    return out


@router.get("/poses")
async def pose_sessions(request: Request) -> JSONResponse:
    sessions = request.app.state.storage.list_pose_sessions()
    busy = {str(d) for d in _recording_dirs(request.app)}
    base = request.app.state.storage.base.resolve()
    for s in sessions:
        s["recording"] = str(base / s["rel"]) in busy
    return JSONResponse({"sessions": sessions})


@router.get("/poses/files")
async def pose_files_list(rel: str, request: Request) -> JSONResponse:
    storage = request.app.state.storage
    d = storage.pose_session_dir(rel)
    if d is None:
        return JSONResponse({"error": "séquence introuvable"}, status_code=404)
    from backend.modes.live_stack.controller import _natural_key
    files = sorted((f for f in d.iterdir() if f.is_file() and f.suffix.lower() == ".fits"), key=_natural_key)
    return JSONResponse({"items": [{"name": f.name, "rel": str(f.relative_to(storage.base)), "type": "fits",
                                    "size_mb": round(f.stat().st_size / 1_000_000, 2)} for f in files]})


@router.get("/poses/zip")
async def pose_zip(rel: str, request: Request) -> Response:
    """Séquence entière en .zip, envoyé au fil de l'eau (sans compression :
    le FITS se compresse mal et le Pi ne doit pas y passer du temps ; aucun
    fichier temporaire, même pour plusieurs Go)."""
    d = request.app.state.storage.pose_session_dir(rel)
    if d is None:
        return Response(status_code=404)
    files = sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() == ".fits")

    def stream():
        import zipfile

        class Sink:   # flux non positionnable : zipfile écrit des descripteurs de données
            def __init__(self):
                self.chunks = []

            def write(self, b):
                self.chunks.append(bytes(b))
                return len(b)

            def flush(self):
                pass

        sink = Sink()
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            for f in files:
                with open(f, "rb") as src, zf.open(f"{d.name}/{f.name}", "w", force_zip64=True) as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
                        if sink.chunks:
                            yield b"".join(sink.chunks)
                            sink.chunks.clear()
                if sink.chunks:
                    yield b"".join(sink.chunks)
                    sink.chunks.clear()
        if sink.chunks:
            yield b"".join(sink.chunks)

    return StreamingResponse(stream(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{d.name}.zip"'})


@router.delete("/poses")
async def pose_delete(rel: str, request: Request) -> JSONResponse:
    """Supprime une séquence entière (refusé pendant son enregistrement)."""
    import shutil

    d = request.app.state.storage.pose_session_dir(rel)
    if d is None:
        return JSONResponse({"error": "séquence introuvable"}, status_code=404)
    if d in _recording_dirs(request.app):
        return JSONResponse({"error": "séquence en cours d'enregistrement"}, status_code=409)
    try:
        shutil.rmtree(d)
    except OSError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"deleted": rel})


@router.get("/file")
async def get_file(rel: str, request: Request) -> Response:
    """Télécharge/affiche un fichier par son chemin relatif (depuis /list)."""
    path = request.app.state.storage.resolve(rel)
    if path is None:
        return Response(status_code=404)
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # Nom d'origine dans Content-Disposition : sans lui, le navigateur
    # enregistre sous « file » (fin de l'URL). « inline » garde l'affichage
    # direct des vignettes et des vidéos.
    return FileResponse(path, media_type=media, filename=path.name, content_disposition_type="inline")


@router.delete("/file")
async def delete_file(rel: str, request: Request) -> JSONResponse:
    """Supprime un fichier de la galerie (un de ceux que /list énumère).
    Refusé pour le fichier en cours d'enregistrement."""
    storage = request.app.state.storage
    path = storage.resolve(rel)
    if path is None or not path.is_file() or not storage.is_gallery_file(path):
        return JSONResponse({"error": "fichier introuvable"}, status_code=404)
    if path.parent.resolve() in _recording_dirs(request.app):
        return JSONResponse({"error": "séquence en cours d'enregistrement"}, status_code=409)
    rec = getattr(request.app.state, "recording", None)
    busy = rec is not None and bool(getattr(rec, "recording", False))
    if busy and getattr(rec, "last_path", None) and Path(rec.last_path).resolve() == path:
        return JSONResponse({"error": "fichier en cours d'enregistrement"}, status_code=409)
    try:
        path.unlink()
    except OSError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return JSONResponse({"deleted": rel})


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

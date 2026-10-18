"""Sert les pages Multicam (web/multicam/, copie non modifiée) sous /mc/.

Les pages référencent leurs fichiers en absolu (/static/ui.css,
importScripts('/static/opencv-bindings.min.js')…), or /static est celui de
Rpicamera3 : on réécrit /static/ → /mc/ à la volée dans le HTML, le JS et le
CSS servis, les fichiers sur disque restent ceux de Multicam (synchronisés
par tools/sync_multicam_web.sh). Les liens de navigation vers Guidage et
Galerie de Multicam sont masqués : leurs routes serveur n'existent pas ici
(guidage = M8S, galerie = onglet Rpicamera3) ; « Caméra » (/) ramène à
l'interface Rpicamera3.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, RedirectResponse, Response

router = APIRouter()

MC_DIR = Path(__file__).resolve().parent.parent.parent / "web" / "multicam"
_TEXT_EXTS = {".html", ".js", ".css"}
_HIDE_NAV = ('<style>/* Rpicamera3 : pages Multicam sans routes ici */'
             'a[href$="guidage.html"],a[href$="photos_gallery.html"]{display:none!important}</style>')


@router.get("/mc")
@router.get("/mc/")
async def mc_index() -> RedirectResponse:
    return RedirectResponse("/mc/live_stack.html")


@router.get("/mc/{path:path}")
async def mc_file(path: str) -> Response:
    target = (MC_DIR / path).resolve()
    try:
        target.relative_to(MC_DIR)
    except ValueError:
        return Response(status_code=404)
    if not target.is_file():
        return Response(status_code=404)
    if target.suffix not in _TEXT_EXTS:
        return FileResponse(target)
    text = target.read_text(encoding="utf-8").replace("/static/", "/mc/")
    if target.suffix == ".html":
        text = text.replace("</head>", _HIDE_NAV + "</head>", 1)
    media = mimetypes.guess_type(target.name)[0] or "text/plain"
    if target.suffix == ".js":
        media = "text/javascript"
    return Response(text, media_type=media + "; charset=utf-8",
                    headers={"Cache-Control": "no-store"})

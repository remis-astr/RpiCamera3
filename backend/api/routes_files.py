"""Explorateur de fichiers pour les modes (rejeu SER, dossiers FITS/DNG,
images) — parcours en lecture seule de quelques racines autorisées.

Les modes désignent un fichier par une référence « racine:chemin/relatif »
(ex. « home:Videos/260407214002.ser ») ; un chemin sans préfixe reste relatif
au stockage Rpicamera3 (compatibilité avec la galerie). resolve_ref() refuse
toute référence qui sort de sa racine.

Racines : le stockage Rpicamera3, le dossier personnel (anciennes captures
Rpicamera2, ~/Videos…) et les supports amovibles montés (/media/<user>/*).
"""
from __future__ import annotations

import getpass
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/files")


def _roots(app) -> dict[str, tuple[str, Path]]:
    roots = {"storage": ("Stockage Rpicamera3", Path(app.state.storage.base)),
             "home": ("Dossier personnel", Path.home())}
    media = Path("/media") / getpass.getuser()
    if media.is_dir():
        for d in sorted(media.iterdir()):
            if d.is_dir():
                roots[f"media-{d.name}"] = (f"Support amovible {d.name}", d)
    return roots


def _inside(root: Path, rel: str) -> Path | None:
    root = root.resolve()
    p = (root / rel).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        return None
    return p


def resolve_ref(app, ref: str) -> Path | None:
    """« racine:chemin » (ou chemin du stockage) → chemin absolu existant, ou
    None si hors racine / introuvable."""
    roots = _roots(app)
    root_id, sep, rel = ref.partition(":")
    if sep and root_id in roots:
        p = _inside(roots[root_id][1], rel)
    else:
        p = app.state.storage.resolve(ref)
    return p if p is not None and p.exists() else None


@router.get("/roots")
async def roots(request: Request) -> JSONResponse:
    return JSONResponse({"roots": [{"id": k, "label": v[0]} for k, v in _roots(request.app).items()]})


@router.get("/list")
async def list_dir(request: Request, root: str = "storage", path: str = "",
                   exts: str = "") -> JSONResponse:
    """Dossiers + fichiers d'extension voulue (exts : « .ser,.fits »), sans
    fichiers cachés. Chaque dossier indique combien de fichiers voulus il
    contient directement (pour choisir un dossier de poses FITS/DNG)."""
    roots_ = _roots(request.app)
    if root not in roots_:
        return JSONResponse({"error": f"racine inconnue : {root}"}, status_code=404)
    base = roots_[root][1].resolve()
    d = _inside(base, path)
    if d is None or not d.is_dir():
        return JSONResponse({"error": "dossier introuvable"}, status_code=404)
    want = {e.strip().lower() for e in exts.split(",") if e.strip()}
    dirs, files = [], []
    try:
        entries = list(d.iterdir())
    except PermissionError:
        return JSONResponse({"error": "accès refusé"}, status_code=403)
    for e in entries:
        if e.name.startswith("."):
            continue
        rel = str(e.relative_to(base))
        try:
            if e.is_dir():
                try:
                    n = sum(1 for f in e.iterdir() if f.suffix.lower() in want) if want else 0
                except PermissionError:
                    continue
                dirs.append({"name": e.name, "path": rel, "count": n})
            elif not want or e.suffix.lower() in want:
                st = e.stat()
                files.append({"name": e.name, "path": rel, "ref": f"{root}:{rel}",
                              "size_mb": round(st.st_size / 1e6, 1), "mtime": st.st_mtime})
        except OSError:
            continue
    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: -x["mtime"])
    here = "" if d == base else str(d.relative_to(base))
    return JSONResponse({
        "root": root, "label": roots_[root][0], "path": here,
        "parent": None if d == base else ("" if d.parent == base else str(d.parent.relative_to(base))),
        "ref": f"{root}:{here}",
        "count": len(files), "dirs": dirs, "files": files[:500],
    })

"""Plate solving depuis l'onglet Capture et ciel tracé sur l'aperçu en direct.

POST /api/sky/solve  {"wide": true}  : quelques images RAW (≈ 2 s de pose en
    tout, 10 au plus) réduites 2×2 et moyennées, résolues par le service
    Skyshot (backend/astrometry). wide : objectif grand angle / fisheye.
GET  /api/sky/overlay : tracé (constellations, étoiles, objets) à l'heure
    actuelle, en coordonnées 0-1 de l'image : la page le dessine par-dessus
    l'aperçu, le flux vidéo n'est pas touché. La caméra est supposée fixe : le
    ciel tourne (rotation sidérale) depuis la résolution.
DELETE /api/sky : oublie la résolution (caméra déplacée).

La résolution vaut pour le mode capteur où elle a été faite (même champ) ;
un autre mode la rend « périmée » (tracé masqué). Elle est gardée sur le
disque (`sky_cal.json` dans le dossier des données) et rechargée au
démarrage : la caméra est supposée fixe ; ✕ (DELETE) l'oublie.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path

import numpy as np
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.api.routes_control import _camera_user
from backend.astrometry import skycal, skyshot

router = APIRouter(prefix="/api/sky")
log = logging.getLogger(__name__)
CAL_FILE = "sky_cal.json"

TOTAL_EXPOSURE_S = 2.0
MAX_FRAMES = 10


class SolveBody(BaseModel):
    wide: bool = True


def _summary(cal: dict, stale: bool) -> dict:
    return {"solved": True, "stale": stale, "ra": cal["ra"], "dec": cal["dec"],
            "fov_deg": cal["fov_width_deg"], "scale_arcsec": cal["scale_arcsec"],
            "matches": cal.get("n_matches"), "rms_px": cal.get("rms_px"), "frames": cal.get("averaged"),
            "solve_s": cal.get("solve_s"), "fisheye": bool(cal.get("circle")),
            "raw_mode": cal.get("raw_mode"), "time": cal["time"]}


def _capture_and_solve(camera, wide: bool) -> dict | None:
    exp_s = max(1e-4, camera.exposure_us / 1e6)
    n = max(1, min(MAX_FRAMES, math.ceil(TOTAL_EXPOSURE_S / exp_s)))
    acc, times, size = None, [], None
    for _ in range(n):
        raw, meta = camera.capture_raw_array()
        a = raw.astype(np.float32)
        acc = a if acc is None else acc + a
        times.append(getattr(meta, "wall_time", time.time()))
        size = (raw.shape[1], raw.shape[0])
    # mode natif : 2×2 + médiane (pixels chauds ; 3,8 s au lieu de 11 s) ;
    # binning/crops : gris pleine taille (voir skycal.raw_gray)
    cal = skycal.solve_gray(skycal.raw_gray(acc / n), sum(times) / n, size, wide=wide)
    if cal:
        cal["averaged"] = n
        cal["raw_mode"] = camera.current_raw_mode.name
    return cal


def _cal_path(app) -> Path:
    return Path(app.state.storage.base) / CAL_FILE


def get_cal(app) -> dict | None:
    """Résolution courante ; à la première demande après un démarrage, relue
    sur le disque."""
    if not hasattr(app.state, "sky_cal"):
        cal = None
        try:
            cal = json.loads(_cal_path(app).read_text())
            log.info("Résolution du ciel relue (%s)", _cal_path(app))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.exception("Résolution du ciel illisible")
        app.state.sky_cal = cal
        app.state.sky_overlay = None
    return app.state.sky_cal


def set_cal(app, cal: dict | None) -> None:
    """Résolution courante, partagée par Capture et JSK (même caméra fixe) :
    tracé de l'aperçu, de l'image JSK et du MP4 JSK. Écrite sur le disque
    (None : fichier supprimé)."""
    app.state.sky_cal = cal
    app.state.sky_overlay = None
    path = _cal_path(app)
    try:
        if cal is None:
            path.unlink(missing_ok=True)
        else:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cal))
            tmp.replace(path)
    except OSError:
        log.exception("Résolution du ciel non enregistrée (%s)", path)
    jsk = getattr(app.state, "jsk", None)
    if jsk is not None:
        jsk.set_sky(cal)


@router.post("/solve")
async def solve(body: SolveBody, request: Request) -> JSONResponse:
    user = _camera_user(request)
    if user:
        return JSONResponse({"error": f"{user} en cours : caméra occupée"}, status_code=409)
    camera = request.app.state.camera
    try:
        cal = await asyncio.to_thread(_capture_and_solve, camera, body.wide)
    except skyshot.SolverUnavailable as e:
        return JSONResponse({"error": str(e)}, status_code=503)
    if not cal:
        return JSONResponse({"solved": False, "message": "ciel non résolu : allonger la pose, "
                             "vérifier la mise au point" + ("" if body.wide else ", ou cocher « grand angle »")})
    await asyncio.to_thread(set_cal, request.app, cal)
    return JSONResponse(_summary(cal, False))


@router.get("/overlay")
async def overlay(request: Request) -> JSONResponse:
    st = request.app.state
    cal = get_cal(request.app)
    if not cal:
        return JSONResponse({"solved": False})
    stale = bool(cal.get("raw_mode")) and cal.get("raw_mode") != st.camera.current_raw_mode.name
    out = _summary(cal, stale)
    if stale:
        return JSONResponse(out)
    ov = getattr(st, "sky_overlay", None)
    if ov is None:
        ov = st.sky_overlay = await asyncio.to_thread(skycal.SkyOverlay, cal)
    w, h = cal["image_size"]
    g = await asyncio.to_thread(ov.geometry, time.time(), (w, h))
    r4 = lambda v: round(v, 4)   # noqa: E731
    out["lines"] = [[[r4(x / w), r4(y / h)] for x, y in seg] for seg in g["lines"]]
    for k in ("names", "stars", "objects"):
        out[k] = [[r4(x / w), r4(y / h), name] for x, y, name in g[k]]
    if cal.get("circle"):
        cx, cy, r = cal["circle"]
        out["circle"] = [r4(cx / w), r4(cy / h), r4(r / w)]
    return JSONResponse(out)


@router.delete("")
async def forget(request: Request) -> JSONResponse:
    set_cal(request.app, None)
    return JSONResponse({"solved": False})

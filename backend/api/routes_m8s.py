"""Relais de l'API du M8S (m8s-ctrl, FastAPI :8080) sous /m8s/.

La page Guidage de la Multicam A7S (web/multicam/guidage.html : monture,
suivi, raquette, catalogue GoTo, plate solve, alignement, autoguidage) parle
à l'API du M8S. Sur l'A7S, nftables relaie le port 8080 de la carte vers le
M8S ; ici le serveur relaie /m8s/<chemin> vers le M8S, ce qui garde la page
sur la même origine (pas de CORS, et ça marche aussi en HTTPS :8443).

Adresses : [m8s] address, une ou plusieurs (point d'accès MULTICAM, CPL…).
La dernière qui a répondu sert tant qu'elle répond ; après un échec, la
requête suivante sonde toutes les adresses (GET /status) et prend la
première qui répond. Sur une adresse de repli (CPL), la première (Wi-Fi
MULTICAM) est ressondée toutes les 30 s : juste après s'être associé, le
M8S met quelques secondes à répondre. Une requête n'est jamais renvoyée vers une autre
adresse : un GoTo ou un arrêt part une fois au plus.

Heure : le M8S (sans horloge matérielle) se recale sur sa caméra guide
(192.168.7.3, en USB), et seulement si celle-ci a reçu l'heure d'un
navigateur. Sur l'A7S, la carte la lui passait ; ici, POST /m8s/time/sync
envoie l'heure du Pi à la caméra guide par le relais du M8S (son port 8000 →
192.168.7.3:8000, m8s-cam-relay). La caméra prévient alors elle-même le M8S
(POST /time/sync par l'USB) : la demande n'est PAS relayée en plus. Deux
recalages simultanés mesurent le même écart et l'appliquent deux fois
(27/11/2026 : M8S et monture avancés de 7,8 jours). Relayée seulement si la
caméra guide ne répond pas. L'heure du Pi n'est envoyée que si elle est sûre
(NTP, ou navigateur d'un autre appareil : control.clock_trusted) : une heure
périmée marquée « reçue d'un navigateur » serait reprise par le M8S et la
monture, y compris pour une séance avec l'A7S. Sinon la demande est relayée
telle quelle (comportement de la page sur l'A7S : le M8S juge l'heure de sa
caméra).

Caméra guide (Minicam derrière le M8S, port 8000 du M8S) : /api/guidecam/
relaie ses images (preview_frame.jpg, pour la mise au point du chercheur) et
ses réglages (mode, pose, gain : canal WebSocket /ws/control de la Minicam,
une connexion courte par demande).

urllib dans un thread : pas de dépendance ajoutée. Délai long pour les
appels qui attendent la fin d'un calcul du M8S (/solve, /center : plusieurs
plate solves et GoTo).
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Request
from pydantic import BaseModel
from fastapi.responses import JSONResponse, Response

from backend.multicam.control import clock_trusted

router = APIRouter()

_TIMEOUT_PROBE = 1.5
_TIMEOUT_GET = 6.0
_TIMEOUT_POST = 15.0
_TIMEOUT_LONG = 240.0
_REPROBE_S = 30.0         # repli : ressonder la 1re adresse
_LONG_PATHS = ("solve", "center", "align/", "mount/home", "mount/steps")
_GUIDE_CAM_PORT = 8000   # relais du M8S vers sa caméra guide

_current: str | None = None   # adresse qui a répondu en dernier
_probed_at = 0.0
_sync_fail_at = -1e9    # dernier sondage bloquant (guide_cam_base_sync)
_probe_lock = asyncio.Lock()


def _candidates(request: Request) -> list[str]:
    addrs = request.app.state.m8s_address
    if isinstance(addrs, str):
        addrs = [addrs]
    out = []
    for a in addrs:
        a = str(a).strip().rstrip("/")
        if a:
            out.append(a if a.startswith("http") else "http://" + a)
    return out


def _forward(url: str, method: str, body: bytes | None, ctype: str | None,
             timeout: float) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=body, method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "application/octet-stream")
    except urllib.error.HTTPError as e:   # erreur du M8S : la transmettre telle quelle
        return e.code, e.read(), e.headers.get("Content-Type", "application/json")


async def _probe(cands: list[str]) -> str | None:
    async def one(base: str) -> bool:
        try:
            status, _, _ = await asyncio.to_thread(_forward, base + "/status", "GET", None, None,
                                                   _TIMEOUT_PROBE)
            return status == 200
        except Exception:
            return False
    ok = await asyncio.gather(*(one(b) for b in cands))
    return next((b for b, good in zip(cands, ok) if good), None)


async def _base(request: Request) -> str | None:
    global _current, _probed_at
    cands = _candidates(request)
    stale = time.monotonic() - _probed_at > _REPROBE_S
    if _current in cands and not (_current != cands[0] and stale):
        return _current
    async with _probe_lock:
        if _current not in cands or (_current != cands[0] and time.monotonic() - _probed_at > _REPROBE_S):
            _probed_at = time.monotonic()
            _current = await _probe(cands) or (_current if _current in cands else None)
    return _current


async def _push_time_to_guide_cam(base: str) -> dict | None:
    """Heure du Pi → caméra guide du M8S ; sa réponse, ou None si injoignable."""
    host = urllib.parse.urlsplit(base).hostname
    url = f"http://{host}:{_GUIDE_CAM_PORT}/system/time"
    body = json.dumps({"epoch_ms": round(time.time() * 1000)}).encode()
    try:
        status, data, _ = await asyncio.to_thread(_forward, url, "POST", body, "application/json", 10.0)
        return json.loads(data) if status == 200 else None
    except Exception:
        return None


def reset_address() -> None:
    """Réseau changé (MULTICAM démarré ou arrêté) : nouvelle recherche."""
    global _current
    _current = None


def m8s_base_sync(app) -> str | None:
    """« http://<M8S>:8080 » pour les appels hors requête (Polar, dans ses
    threads) : adresse du relais si connue, sinon première qui répond
    (sondage bloquant, 1,5 s max par adresse, pas plus d'une fois par 10 s
    si le M8S est absent)."""
    global _current, _probed_at, _sync_fail_at
    addrs = app.state.m8s_address
    cands = [a if str(a).startswith("http") else "http://" + str(a).strip().rstrip("/")
             for a in ([addrs] if isinstance(addrs, str) else addrs)]
    base = _current if _current in cands else None
    if base is None and time.monotonic() - _sync_fail_at > 10.0:
        _sync_fail_at = time.monotonic()
        for c in cands:
            try:
                if _forward(c + "/status", "GET", None, None, _TIMEOUT_PROBE)[0] == 200:
                    base = _current = c
                    _probed_at = time.monotonic()
                    break
            except Exception:
                continue
    return base


def guide_cam_base_sync(app) -> str | None:
    """« http://<M8S>:8000 » : caméra guide (Minicam) derrière le M8S."""
    base = m8s_base_sync(app)
    return f"http://{urllib.parse.urlsplit(base).hostname}:{_GUIDE_CAM_PORT}" if base else None


def _m8s_json(base: str, path: str, body: dict | None = None, timeout: float = _TIMEOUT_GET) -> dict:
    data = None if body is None else json.dumps(body).encode()
    status, raw, _ = _forward(base + path, "GET" if body is None else "POST", data,
                              None if body is None else "application/json", timeout)
    try:
        out = json.loads(raw)
    except ValueError:
        out = {"detail": raw[:200].decode(errors="replace")}
    if status != 200:
        raise RuntimeError(f"M8S {path} : {out.get('detail', status)}")
    return out


RA_ROTATE_RATE = 8          # vitesse de raquette OnStep « ½ max »
RA_ROTATE_TIMEOUT_S = 90.0


def rotate_ra_sync(app, deg: float, direction: str, abort, progress=None) -> float:
    """Fait tourner l'axe AD d'une monture équatoriale d'environ deg degrés
    (raquette du M8S, sens w/e), déclinaison inchangée : boucle fermée sur
    l'AD lue sur la monture. La raquette du M8S est « à homme mort » : l'appui
    est renouvelé toutes les 0,25 s et l'axe s'arrête seul si le Pi se tait.
    abort : threading.Event (Annuler). progress(fait_deg) facultatif.
    Rend l'angle parcouru (°, d'après la monture)."""
    base = m8s_base_sync(app)
    if base is None:
        raise RuntimeError("M8S injoignable")
    st = _m8s_json(base, "/status")
    if not st.get("connected"):
        raise RuntimeError("monture non connectée au M8S")
    if st.get("mount_type") not in ("GEM", "FORK"):
        raise RuntimeError(f"monture {st.get('mount_type')} : rotation AD réservée aux montures équatoriales")
    ra0 = float(st["ra_h"])
    done = 0.0
    t0 = time.monotonic()
    try:
        while done < deg - 0.3:
            if abort.is_set():
                raise RuntimeError("annulé")
            if time.monotonic() - t0 > RA_ROTATE_TIMEOUT_S:
                raise RuntimeError(f"rotation AD trop lente ({done:.1f}° en {RA_ROTATE_TIMEOUT_S:.0f} s)")
            _m8s_json(base, "/paddle/press", {"direction": direction, "rate": RA_ROTATE_RATE})
            time.sleep(0.25)
            ra = float(_m8s_json(base, "/status")["ra_h"])
            done = abs(((ra - ra0) * 15.0 + 180.0) % 360.0 - 180.0)
            if progress:
                progress(done)
            if time.monotonic() - t0 > 8.0 and done < 0.2:
                raise RuntimeError("l'axe AD ne tourne pas (limite de méridien ou d'horizon ?)")
    finally:
        try:
            _m8s_json(base, "/paddle/release", {"direction": direction})
        except Exception:
            try:
                _m8s_json(base, "/mount/stop", {})
            except Exception:
                pass   # l'homme mort du M8S arrête l'axe en 0,8 s sans appui
    time.sleep(1.0)   # amortir les vibrations avant la pose
    st = _m8s_json(base, "/status")
    return abs(((float(st["ra_h"]) - ra0) * 15.0 + 180.0) % 360.0 - 180.0)


def tracking_sync(app, on: bool | None = None) -> bool:
    """Suivi de la monture : None → état actuel ; True/False → le règle."""
    base = m8s_base_sync(app)
    if base is None:
        raise RuntimeError("M8S injoignable")
    if on is None:
        st = _m8s_json(base, "/status")
        if not st.get("connected"):
            raise RuntimeError("monture non connectée au M8S")
        return bool(st.get("tracking"))
    _m8s_json(base, "/mount/track", {"action": "start" if on else "stop"})
    return on


def goto_sync(app, ra_deg: float, dec_deg: float, abort) -> None:
    """GoTo puis attente de l'arrêt du mouvement (position stable 3 s)."""
    base = m8s_base_sync(app)
    if base is None:
        raise RuntimeError("M8S injoignable")
    _m8s_json(base, "/mount/slew", {"ra_h": ra_deg / 15.0, "dec_deg": dec_deg})
    t0, last, still = time.monotonic(), None, 0.0
    while time.monotonic() - t0 < 240.0:
        if abort.is_set():
            _m8s_json(base, "/mount/stop", {})
            raise RuntimeError("annulé")
        time.sleep(1.0)
        st = _m8s_json(base, "/status")
        pos = (float(st["ra_h"]) * 15.0, float(st["dec_deg"]))
        if last is not None:
            # En suivi, l'AD lue reste fixe ; en mouvement, elle et la Déc varient
            moved = abs(((pos[0] - last[0]) + 180.0) % 360.0 - 180.0) + abs(pos[1] - last[1])
            still = still + 1.0 if moved < 0.01 else 0.0
            if still >= 3.0 and time.monotonic() - t0 > 4.0:
                time.sleep(1.0)   # amortir les vibrations
                return
        last = pos
    raise RuntimeError("GoTo trop long (4 min)")


@router.get("/api/m8s/info")
async def m8s_info(request: Request) -> JSONResponse:
    return JSONResponse({"addresses": _candidates(request), "current": await _base(request)})


@router.api_route("/m8s/{path:path}", methods=["GET", "POST"])
async def m8s_relay(path: str, request: Request) -> Response:
    global _current
    base = await _base(request)
    if base is None:
        return JSONResponse({"detail": "M8S injoignable (" + ", ".join(_candidates(request)) + ")"},
                            status_code=502)
    url = f"{base}/{path}"
    if request.url.query:
        url += "?" + request.url.query
    if path == "time/sync" and request.method == "POST" and await asyncio.to_thread(clock_trusted):
        cam = await _push_time_to_guide_cam(base)
        if cam is not None:   # la caméra guide prévient le M8S elle-même
            await asyncio.sleep(1.5)   # laisser le M8S se recaler avant la relecture par la page
            return JSONResponse({"guide_camera": cam.get("action", "?"), "m8s": "prévenu par la caméra guide"})
    body = await request.body() if request.method == "POST" else None
    if request.method == "GET":
        timeout = _TIMEOUT_GET
    else:
        timeout = _TIMEOUT_LONG if path.startswith(_LONG_PATHS) else _TIMEOUT_POST
    try:
        status, data, ctype = await asyncio.to_thread(
            _forward, url, request.method, body, request.headers.get("content-type"), timeout)
    except Exception as exc:   # M8S éteint, changé de réseau, délai dépassé
        if _current == base:
            _current = None    # nouvelle recherche à la requête suivante
        return JSONResponse({"detail": f"M8S injoignable ({base}) : {exc}"}, status_code=502)
    return Response(data, status_code=status, media_type=ctype, headers={"Cache-Control": "no-store"})


# ── Caméra guide (Minicam reliée au M8S) ────────────────────────────────
_CAM_KEYS = ("raw_mode", "raw_modes", "exposure_ms", "gain", "gain_max", "sensor")


async def _cam_host(request: Request) -> str | None:
    base = await _base(request)
    return urllib.parse.urlsplit(base).hostname if base else None


async def _cam_ws(host: str, cmds: list[dict]) -> tuple[list[dict], dict]:
    """Envoie cmds sur /ws/control de la caméra guide : (réponses, état)."""
    import websockets   # fourni avec uvicorn[standard]

    async def reply(ws) -> dict:
        while True:   # la Minicam pousse aussi des évènements : garder la réponse
            r = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if r.get("cmd") in ("ack", "error", "status"):
                return r
    async with websockets.connect(f"ws://{host}:{_GUIDE_CAM_PORT}/ws/control", open_timeout=5) as ws:
        out = []
        for c in cmds:
            await ws.send(json.dumps(c))
            out.append(await reply(ws))
        await ws.send(json.dumps({"cmd": "status"}))
        st = await reply(ws)
    return out, {k: st.get(k) for k in _CAM_KEYS}


@router.get("/api/guidecam/frame.jpg")
async def guidecam_frame(request: Request) -> Response:
    host = await _cam_host(request)
    if host is None:
        return Response(status_code=502)
    try:
        status, data, ctype = await asyncio.to_thread(
            _forward, f"http://{host}:{_GUIDE_CAM_PORT}/preview_frame.jpg", "GET", None, None, _TIMEOUT_GET)
    except Exception:
        return Response(status_code=502)
    return Response(data, status_code=status, media_type=ctype, headers={"Cache-Control": "no-store"})


@router.get("/api/guidecam/status")
async def guidecam_status(request: Request) -> JSONResponse:
    host = await _cam_host(request)
    if host is None:
        return JSONResponse({"detail": "M8S injoignable"}, status_code=502)
    try:
        _, st = await _cam_ws(host, [])
    except Exception as exc:
        return JSONResponse({"detail": f"caméra guide injoignable : {exc}"}, status_code=502)
    return JSONResponse(st)


class GuideCamSet(BaseModel):
    mode: str | None = None
    exposure_ms: float | None = None
    gain: float | None = None


@router.post("/api/guidecam/set")
async def guidecam_set(body: GuideCamSet, request: Request) -> JSONResponse:
    host = await _cam_host(request)
    if host is None:
        return JSONResponse({"detail": "M8S injoignable"}, status_code=502)
    cmds = []
    if body.mode is not None:
        cmds.append({"cmd": "set_mode", "value": body.mode})
    if body.exposure_ms is not None:
        cmds.append({"cmd": "set_exposure", "value_ms": body.exposure_ms})
    if body.gain is not None:
        cmds.append({"cmd": "set_gain", "value": body.gain})
    try:
        replies, st = await _cam_ws(host, cmds)
    except Exception as exc:
        return JSONResponse({"detail": f"caméra guide injoignable : {exc}"}, status_code=502)
    err = next((r.get("detail") for r in replies if r.get("cmd") == "error"), None)
    if err:
        return JSONResponse({"detail": err, **st}, status_code=400)
    return JSONResponse(st)

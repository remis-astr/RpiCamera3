from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
from pathlib import Path

import uvicorn

from backend.config import load_config

log = logging.getLogger("rpicamera3")


def _server_opts(cfg) -> dict:
    """Options uvicorn, passées seulement si la version installée les a.

    - permessage-deflate (négocié d'office par les navigateurs) compresse
      chaque image du flux /ws/raw en zlib, en Python : vrai goulot du flux
      (constaté chez Multicam, et ici : RAW16 plein champ 1 img/s). La
      compression utile est zstd, choisie par le client.
    - Arrêt : un flux d'aperçu MJPEG ou /ws/raw ouvert par un navigateur ne
      se ferme jamais de lui-même ; sans délai, uvicorn l'attendait et
      systemd ne tuait le service qu'au bout de 90 s."""
    params = inspect.signature(uvicorn.Config).parameters
    opts = {}
    if "ws_per_message_deflate" in params:
        opts["ws_per_message_deflate"] = bool(cfg["api"].get("ws_deflate", False))
    if "timeout_graceful_shutdown" in params:
        opts["timeout_graceful_shutdown"] = 3
    return opts


def _tls_files(cfg) -> tuple[Path, Path] | None:
    """Certificat/clé si [api] https_port est réglé et que
    tools/rpicamera3-tls-setup les a créés ; None = HTTP seul."""
    port = int(cfg["api"].get("https_port", 0) or 0)
    if not port:
        return None
    tls_dir = Path(cfg["api"].get("tls_dir", "/etc/rpicamera3/tls"))
    cert, key = tls_dir / "server.crt", tls_dir / "server.key"
    if not (cert.is_file() and key.is_file()):
        log.warning("https_port=%d mais %s / %s absents — lancer tools/rpicamera3-tls-setup ; HTTP seul",
                    port, cert, key)
        return None
    return cert, key


async def _serve_http_and_https(cfg, cert: Path, key: Path) -> None:
    """HTTP + HTTPS dans le même processus, sur la même application (une
    seule caméra). Les navigateurs n'exposent WebGPU que sur une page sûre :
    sans HTTPS, les pages Multicam calculent sur le processeur du téléphone.
    Le Pi 5 a l'AES matériel : pas besoin de forcer ChaCha20 comme Multicam
    sur Pi Zero. Le cycle de vie (ouverture caméra) ne tourne que côté HTTP."""
    from backend.api.app import app

    host = cfg["api"]["host"]
    http = uvicorn.Server(uvicorn.Config(app, host=host, port=cfg["api"]["port"], **_server_opts(cfg)))
    https = uvicorn.Server(uvicorn.Config(
        app, host=host, port=int(cfg["api"]["https_port"]), lifespan="off",
        ssl_certfile=str(cert), ssl_keyfile=str(key), **_server_opts(cfg)))
    log.info("HTTPS actif sur le port %s (%s)", cfg["api"]["https_port"], cert)
    await asyncio.gather(http.serve(), https.serve())


# Allocateur glibc : sans réglage, chaque thread qui a manipulé de grandes
# images (preview, encodage, Halide, modes) garde sa propre réserve de 64 Mo
# jamais rendue au système, et le seuil mmap « dynamique » monte jusqu'à
# 32 Mo — une image de 8 Mo libérée reste alors en réserve. Mesuré au repos :
# 1,2 Go de RSS dont ~900 Mo de réserves (Pi 5 à 3,9 Go). Deux réserves au
# plus, et toute allocation > 1 Mo en mmap, rendue dès sa libération.
_MALLOC_ENV = {"MALLOC_ARENA_MAX": "2", "MALLOC_MMAP_THRESHOLD_": "1048576",
               "MALLOC_TRIM_THRESHOLD_": "1048576"}


def _ensure_malloc_env() -> None:
    """glibc lit ces variables au démarrage du processus : si elles manquent,
    on se relance avec (quel que soit le lanceur : script, systemd, terminal)."""
    if all(os.environ.get(k) == v for k, v in _MALLOC_ENV.items()):
        return
    os.environ.update(_MALLOC_ENV)
    os.execv(sys.executable, [sys.executable, "-m", "backend", *sys.argv[1:]])


def main() -> None:
    _ensure_malloc_env()
    cfg = load_config()
    tls = _tls_files(cfg)
    if tls:
        asyncio.run(_serve_http_and_https(cfg, *tls))
    else:
        uvicorn.run("backend.api.app:app", host=cfg["api"]["host"], port=cfg["api"]["port"],
                    reload=False, **_server_opts(cfg))


if __name__ == "__main__":
    main()

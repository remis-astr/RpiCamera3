"""Arrêt automatique des traitements « à regarder » sans spectateur.

L'aperçu JSK (live SANS enregistrement) et la Collimation n'ont d'intérêt
que si une fenêtre les affiche : l'onglet web interroge leur /status tant
qu'il est ouvert. Si plus personne ne l'a fait depuis IDLE_STOP_S (onglet
fermé, téléphone en veille), on les arrête pour rendre le CPU et le
capteur. Ce qui produit un résultat (enregistrement MP4, rendu SER, stacks
Lucky/Live) continue, fenêtre ou pas.
"""
from __future__ import annotations

import asyncio
import logging
import time

from backend.api.routes_preview import resume_preview

log = logging.getLogger(__name__)

IDLE_STOP_S = 60.0
CHECK_PERIOD_S = 10.0


def mark_seen(app, name: str) -> None:
    """Un client regarde le mode `name` ('jsk' | 'collimation')."""
    app.state.ui_seen[name] = time.monotonic()


def _idle(app, name: str, now: float) -> bool:
    seen = app.state.ui_seen.get(name)
    return seen is None or now - seen > IDLE_STOP_S


def _check(app) -> None:
    now = time.monotonic()
    jsk = getattr(app.state, "jsk", None)
    if jsk is not None and jsk.mode == "live" and not jsk.recording and _idle(app, "jsk", now):
        log.warning("Aperçu JSK sans spectateur depuis %.0f s : arrêt", IDLE_STOP_S)
        jsk.stop()
        resume_preview(app)
    collim = getattr(app.state, "collimation", None)
    if collim is not None and collim.source is not None and _idle(app, "collimation", now):
        log.warning("Collimation sans spectateur depuis %.0f s : arrêt", IDLE_STOP_S)
        collim.stop()


async def run(app) -> None:
    while True:
        await asyncio.sleep(CHECK_PERIOD_S)
        try:
            # stop() joint le thread du mode (jusqu'à 10 s) : hors boucle asyncio
            await asyncio.to_thread(_check, app)
        except Exception:
            log.exception("Chien de garde d'inactivité en échec")

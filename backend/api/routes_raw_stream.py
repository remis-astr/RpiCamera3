"""Flux RAW interactif pour l'UI web (/ws/raw).

Protocole repris de Multicam : trames binaires
`[uint32 BE longueur JSON][JSON métadonnées][payload]`, contrôle par
messages JSON du client (set_rate, set_roi, set_bitdepth, set_format,
set_preselect, set_compression, credit/stop). C'est le canal que
consomment les pages de mode (Lucky Stack, Live Stack, JSK Live, Galaxy,
Collimation) — distinct de /guide/frame qui lui est réservé à M8S.

Le flux lui-même (débit, ROI, présélection qualité) sera piloté par le
mode actif une fois les pipelines backend/modes/* écrits ; ce module ne
fournit que le transport et l'enveloppe de trame, communs à tous les modes.
"""
from __future__ import annotations

import json
import logging
import struct

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

log = logging.getLogger(__name__)

router = APIRouter()


def encode_frame(meta: dict, payload: bytes) -> bytes:
    header = json.dumps(meta).encode("utf-8")
    return struct.pack(">I", len(header)) + header + payload


@router.websocket("/ws/raw")
async def ws_raw(websocket: WebSocket) -> None:
    await websocket.accept()
    websocket.app.state.raw_clients += 1
    try:
        while True:
            msg = await websocket.receive_json()
            action = msg.get("action")
            # set_rate / set_roi / set_bitdepth / set_format / set_preselect /
            # set_compression / credit / stop : état par connexion, à relier
            # au mode actif quand backend/modes/* existera.
            log.debug("ws/raw control: %s", action)
    except WebSocketDisconnect:
        pass
    finally:
        websocket.app.state.raw_clients -= 1

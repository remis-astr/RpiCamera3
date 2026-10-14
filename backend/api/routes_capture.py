"""Capture de base : Photo (still JPEG/PNG/FITS). Vidéo et AllSky n'ont pas
d'équivalent chez Multicam (celui-ci ne fait que du still/guidage) — ils
seront portés directement depuis Rpicamera2 (voir backend/capture/video.py
et backend/capture/allsky.py, encore à écrire).
"""
from __future__ import annotations

import asyncio
import io
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import Response

from backend.capture.fits_writer import fits_black_level, write_fits

router = APIRouter(prefix="/api/capture")

PHOTOS_DIR = Path.home() / "Pictures" / "rpicamera3"


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:21]


@router.get("/photo.png")
async def capture_png(request: Request) -> Response:
    from PIL import Image

    camera = request.app.state.camera
    jpeg = await asyncio.get_event_loop().run_in_executor(None, camera.capture_preview_jpeg, 95)
    image = Image.open(io.BytesIO(jpeg))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    content = buf.getvalue()

    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"rpicamera3_{_ts()}.png"
    (PHOTOS_DIR / filename).write_bytes(content)
    return Response(
        content=content,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/photo.fits")
async def capture_fits(request: Request) -> Response:
    camera = request.app.state.camera
    data, meta = await asyncio.get_event_loop().run_in_executor(None, camera.capture_raw_array)
    black_level = fits_black_level(meta, camera.profile)
    content = write_fits(data, meta, black_level=black_level)

    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"rpicamera3_{_ts()}.fits"
    (PHOTOS_DIR / filename).write_bytes(content)
    return Response(
        content=content,
        media_type="application/fits",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

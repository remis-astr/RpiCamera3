"""Capture de base : Photo (still JPEG/PNG/FITS). Vidéo et AllSky n'ont pas
d'équivalent chez Multicam (celui-ci ne fait que du still/guidage) — ils
seront portés directement depuis Rpicamera2 (voir backend/capture/video.py
et backend/capture/allsky.py, encore à écrire).
"""
from __future__ import annotations

import asyncio
import io

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from backend.capture.fits_writer import fits_black_level, true_values, write_fits

router = APIRouter(prefix="/api/capture")

@router.get("/photo.png")
async def capture_png(request: Request) -> Response:
    from PIL import Image

    camera = request.app.state.camera
    if camera.raw_only:
        return JSONResponse({"error": "photo PNG indisponible pendant un SER ou un empilement (FITS possible)"},
                            status_code=409)
    jpeg = await asyncio.get_event_loop().run_in_executor(None, camera.capture_preview_jpeg, 95)
    image = Image.open(io.BytesIO(jpeg))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    content = buf.getvalue()

    path = request.app.state.storage.photo_path("png")
    path.write_bytes(content)
    return Response(
        content=content,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


@router.get("/photo.fits")
async def capture_fits(request: Request) -> Response:
    camera = request.app.state.camera
    data, meta = await asyncio.get_event_loop().run_in_executor(None, camera.capture_raw_array)
    black_level = fits_black_level(meta, camera.profile)
    content = write_fits(true_values(data, meta.bits), meta, black_level=black_level)

    path = request.app.state.storage.photo_path("fits")
    path.write_bytes(content)
    return Response(
        content=content,
        media_type="application/fits",
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )

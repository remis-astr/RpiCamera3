from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter()


@router.get("/api/health")
async def health(request: Request) -> dict:
    camera = request.app.state.camera
    return {
        "ok": request.app.state.camera_error is None,
        "camera_error": request.app.state.camera_error,
        "sensor": camera.profile.name if camera else None,
        "raw_mode": camera.raw_mode if camera else None,
        "ui_name": request.app.state.ui_name,
        "role": request.app.state.role_mode,
    }

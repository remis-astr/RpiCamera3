"""Routes d'enregistrement : vidéo (SER/H264/MJPEG), timelapse, allsky.

Une seule acquisition longue à la fois (la caméra est partagée) : l'état vit
dans app.state.recording. Les moteurs sous-jacents (backend/capture/*) tournent
déjà en thread ; ces routes ne font que les piloter et exposer leur état.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.capture.allsky import AllSkySession
from backend.capture.timelapse import TimelapseConfig, TimelapseSession
from backend.capture.video import VideoRecorder

router = APIRouter(prefix="/api/record")


def _busy(request: Request) -> bool:
    r = getattr(request.app.state, "recording", None)
    if r is None:
        return False
    # VideoRecorder.recording / Session.state.running
    if hasattr(r, "recording"):
        return bool(r.recording)
    st = getattr(r, "state", None)
    return bool(st and st.running)


class VideoBody(BaseModel):
    format: str = "ser"                 # ser | h264 | mjpeg
    duration_s: float = Field(10.0, gt=0)
    fps: float = 0.0


class TimelapseBody(BaseModel):
    interval_s: float = Field(30.0, gt=0)
    max_frames: int = 0
    duration_s: float = 0.0
    save_jpeg: bool = True
    save_fits: bool = False


class AllSkyBody(BaseModel):
    interval_s: float = Field(30.0, gt=0)
    mean_target: float = Field(0.30, ge=0, le=1)
    save_jpeg: bool = True
    save_fits: bool = False


@router.post("/video")
async def start_video(body: VideoBody, request: Request) -> JSONResponse:
    if _busy(request):
        return JSONResponse({"error": "acquisition déjà en cours"}, status_code=409)
    camera = request.app.state.camera
    storage = request.app.state.storage
    rec = VideoRecorder(camera)
    request.app.state.recording = rec
    if body.format == "ser":
        path = storage.video_path("ser")
        rec.record_ser_raw(path, body.duration_s, body.fps)
    elif body.format in ("h264", "mjpeg"):
        import threading
        path = storage.video_path(body.format)
        threading.Thread(target=rec.record_encoded,
                         args=(path, body.duration_s, body.format),
                         daemon=True).start()
    else:
        return JSONResponse({"error": "format: ser | h264 | mjpeg"}, status_code=400)
    return JSONResponse({"started": True, "format": body.format, "path": str(path)})


@router.post("/timelapse")
async def start_timelapse(body: TimelapseBody, request: Request) -> JSONResponse:
    if _busy(request):
        return JSONResponse({"error": "acquisition déjà en cours"}, status_code=409)
    cfg = TimelapseConfig(interval_s=body.interval_s, max_frames=body.max_frames,
                          duration_s=body.duration_s, save_jpeg=body.save_jpeg,
                          save_fits=body.save_fits)
    session = TimelapseSession(request.app.state.camera, cfg,
                               base_dir=request.app.state.storage.timelapse_dir())
    request.app.state.recording = session
    st = session.start()
    return JSONResponse({"started": True, "session_id": st.session_id})


@router.post("/allsky")
async def start_allsky(body: AllSkyBody, request: Request) -> JSONResponse:
    if _busy(request):
        return JSONResponse({"error": "acquisition déjà en cours"}, status_code=409)
    allsky = AllSkySession(request.app.state.camera, interval_s=body.interval_s,
                           save_jpeg=body.save_jpeg, save_fits=body.save_fits)
    allsky.controller.mean_target = body.mean_target
    allsky.session.base_dir = request.app.state.storage.allsky_dir()
    request.app.state.recording = allsky
    st = allsky.start()
    return JSONResponse({"started": True, "session_id": st.session_id})


@router.post("/stop")
async def stop_recording(request: Request) -> JSONResponse:
    r = getattr(request.app.state, "recording", None)
    if r is None:
        return JSONResponse({"stopped": False, "message": "rien en cours"})
    r.stop()
    return JSONResponse({"stopped": True})


@router.get("/status")
async def recording_status(request: Request) -> JSONResponse:
    r = getattr(request.app.state, "recording", None)
    if r is None:
        return JSONResponse({"active": False})
    busy = _busy(request)
    info: dict = {"active": busy}
    if hasattr(r, "frames_written"):
        info["frames"] = r.frames_written
    st = getattr(r, "state", None)
    if st is not None:
        info["session_id"] = st.session_id
        info["frames"] = st.frame_count
    if hasattr(r, "gain"):
        info["gain"] = round(float(r.gain), 1)
    return JSONResponse(info)

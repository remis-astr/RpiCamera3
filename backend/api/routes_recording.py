"""Routes d'enregistrement : vidéo (SER/H264/MJPEG), timelapse, allsky.

Une seule acquisition longue à la fois (la caméra est partagée) : l'état vit
dans app.state.recording. Les moteurs sous-jacents (backend/capture/*) tournent
déjà en thread ; ces routes ne font que les piloter et exposer leur état.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.capture.allsky import AllSkyConfig, AllSkySession, assemble_video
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
    duration_s: float = Field(0.0, ge=0)                 # 0 = jusqu'à l'arrêt
    gain_mode: Literal["auto", "fixed"] = "auto"
    mean_target: float = Field(0.30, ge=0.05, le=0.8)
    mean_threshold: float = Field(0.05, ge=0.01, le=0.2)
    max_gain: float = Field(64.0, ge=1.0, le=1000.0)
    exposure_ms: float = Field(0.0, ge=0.0, le=120000.0)  # 0 = pose courante
    stack_count: int = Field(1, ge=1, le=10)
    stretch: bool = False
    save_fits: bool = False
    video: bool = True
    video_fps: int = Field(25, ge=5, le=60)
    cleanup_jpegs: bool = False


class AllSkyVideoBody(BaseModel):
    session_id: str
    video_fps: int = Field(25, ge=5, le=60)
    cleanup_jpegs: bool = False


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
    storage = request.app.state.storage
    cfg = AllSkyConfig(**{k: v for k, v in body.model_dump().items() if k != "exposure_ms"},
                       exposure_us=int(body.exposure_ms * 1000))
    allsky = AllSkySession(request.app.state.camera, cfg, video_dir=storage._dated("videos"))
    allsky.session.base_dir = storage.allsky_dir()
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
    if isinstance(r, AllSkySession):
        info["kind"] = "allsky"
        info["mean"] = None if r.last_mean is None else round(r.last_mean, 3)
        info["target"] = r.config.mean_target
        info["video"] = r.video
    return JSONResponse(info)


@router.post("/allsky/video")
async def allsky_video(body: AllSkyVideoBody, request: Request) -> JSONResponse:
    """Assemble (ou réassemble à une autre cadence) la vidéo d'une session
    AllSky existante."""
    import asyncio

    storage = request.app.state.storage
    d = storage.allsky_dir() / body.session_id
    if "/" in body.session_id or not d.is_dir():
        return JSONResponse({"error": "session introuvable"}, status_code=404)
    out = storage._dated("videos") / f"allsky_{body.session_id}_{body.video_fps}fps.mp4"
    res = await asyncio.get_event_loop().run_in_executor(
        None, assemble_video, d, out, body.video_fps, body.cleanup_jpegs)
    if not res["ok"]:
        return JSONResponse({"error": res["error"]}, status_code=400)
    res["path"] = str(out.relative_to(storage.base))
    return JSONResponse(res)

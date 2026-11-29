"""Routes d'enregistrement : vidéo (SER/MP4), timelapse, allsky.

Une seule acquisition longue à la fois (la caméra est partagée) : l'état vit
dans app.state.recording. Les moteurs sous-jacents (backend/capture/*) tournent
déjà en thread ; ces routes ne font que les piloter et exposer leur état.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.api.routes_preview import pause_preview, resume_preview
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
    format: str = "ser"                 # ser | mp4
    video_width: int = Field(1920, ge=0)  # MP4 : largeur maximale (0 = pleine taille)
    duration_s: float = Field(10.0, gt=0)
    fps: float = Field(0.0, ge=0)       # SER : 0 = toutes les images du capteur
    bits: Literal[0, 8] = 0             # SER : 0 = profondeur du capteur, 8 = octet de poids fort
    roi_w: int = Field(0, ge=0)         # SER : recadrage logiciel centré (0 = image entière)
    roi_h: int = Field(0, ge=0)
    max_frames: int = Field(0, ge=0)
    timestamp: bool = True              # MP4 : date/heure incrustées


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
    timestamp: bool = True              # date/heure incrustées dans chaque vue
    constellations: bool = True         # étalonnage de la séance + ciel tracé sur la vidéo


class AllSkyVideoBody(BaseModel):
    session_id: str
    video_fps: int = Field(25, ge=5, le=60)
    cleanup_jpegs: bool = False
    constellations: bool = True         # ciel tracé (séance étalonnée au besoin)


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
        roi = (body.roi_w, body.roi_h) if body.roi_w and body.roi_h else None
        # L'aperçu copie le flux main dans le thread caméra de picamera2, celui
        # qui nous passe chaque image : en pause pendant la capture.
        # Flux main réduit pendant la capture (aperçu inutile, voir
        # CameraController.set_raw_only) ; rétabli dès la fin de la capture,
        # hors du thread caméra (request_stop peut y être appelé).
        app = request.app
        pause_preview(app)
        await asyncio.to_thread(camera.set_raw_only, "ser", True)

        def _capture_end() -> None:
            def _restore() -> None:
                camera.set_raw_only("ser", False)
                resume_preview(app)
            threading.Thread(target=_restore, daemon=True, name="ser-restore").start()

        try:
            rec.record_ser_raw(path, body.duration_s, body.fps, bits=body.bits, roi=roi,
                               max_frames=body.max_frames, on_capture_end=_capture_end)
        except (RuntimeError, OSError) as e:
            await asyncio.to_thread(camera.set_raw_only, "ser", False)
            resume_preview(app)
            request.app.state.recording = None
            return JSONResponse({"error": str(e)}, status_code=507)
        return JSONResponse({"started": True, "format": "ser", "path": str(path), "ser": rec.status()})
    elif body.format == "mp4":
        # Flux main réduit à la largeur demandée le temps de la vidéo (relance
        # du flux : aperçu en pause pendant la relance), rétabli à la fin.
        path = storage.video_path("mp4")
        app = request.app
        pause_preview(app)
        try:
            await asyncio.to_thread(camera.set_video_width, body.video_width)
        finally:
            resume_preview(app)

        def _end() -> None:
            pause_preview(app)
            try:
                camera.set_video_width(0)
            finally:
                resume_preview(app)

        threading.Thread(target=rec.record_mp4, args=(path, body.duration_s),
                         kwargs={"on_end": _end, "timestamp": body.timestamp}, daemon=True, name="video-mp4").start()
    else:
        request.app.state.recording = None
        return JSONResponse({"error": "format: ser | mp4"}, status_code=400)
    return JSONResponse({"started": True, "format": body.format, "path": str(path)})


@router.get("/ser/estimate")
async def ser_estimate(request: Request, bits: int = 0, roi_w: int = 0, roi_h: int = 0) -> JSONResponse:
    """Taille d'image, débit, durée tenue par le tampon RAM au réglage courant."""
    from backend.capture.ser_recorder import estimate
    roi = (roi_w, roi_h) if roi_w and roi_h else None
    return JSONResponse(estimate(request.app.state.camera, request.app.state.storage._dated("videos"),
                                 8 if bits == 8 else 0, roi))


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
    ser = r.status() if isinstance(r, VideoRecorder) else None
    if ser is not None:
        info["kind"] = "ser"
        info["ser"] = ser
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
        info["sky"] = r.skycal.state() if r.skycal is not None else None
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
        None, assemble_video, d, out, body.video_fps, body.cleanup_jpegs, body.constellations)
    if not res["ok"]:
        return JSONResponse({"error": res["error"]}, status_code=400)
    res["path"] = str(out.relative_to(storage.base))
    return JSONResponse(res)

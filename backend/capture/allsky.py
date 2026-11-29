"""AllSky — capture continue non surveillée avec régulation auto-gain.

AllSky = un Timelapse (voir timelapse.py) + un contrôleur qui ajuste le gain
pour maintenir une luminosité moyenne cible, image après image (le ciel
passe du crépuscule à la nuit noire : le gain doit suivre tout seul).

Contrôleur porté de Rpicamera2 (libastrostack/allsky.py, AllskyMeanController),
inspiré de l'algorithme "mean target" du projet AllSky
(https://github.com/AllskyTeam/allsky) : mesure la luminosité moyenne d'une
ROI centrale (50%), proportionnel vers la cible, lissage par historique.
Adapté pour mesurer directement un array (pas un fichier).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from backend.capture.timelapse import TimelapseConfig, TimelapseSession
from backend.processing.timestamp import draw_timestamp

log = logging.getLogger(__name__)


class AllskyMeanController:
    def __init__(self, mean_target: float = 0.30, mean_threshold: float = 0.05,
                 min_gain: float = 1.0, max_gain: float = 64.0, history_size: int = 3):
        self.mean_target = mean_target
        self.mean_threshold = mean_threshold
        self.min_gain = min_gain
        self.max_gain = max_gain
        self.history_size = history_size
        self._history: list[float] = []

    @staticmethod
    def measure_mean(gray_or_rgb: np.ndarray) -> float:
        """Luminosité moyenne [0,1] de la ROI centrale (50%)."""
        img = gray_or_rgb
        if img.ndim == 3:
            img = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        h, w = img.shape
        y0, x0 = h // 4, w // 4
        roi = img[y0:y0 + h // 2, x0:x0 + w // 2]
        scale = 255.0 if img.dtype == np.uint8 else float(np.iinfo(img.dtype).max)
        return float(np.mean(roi)) / scale

    def update(self, current_gain: float, measured_mean: float | None) -> float:
        """Nouveau gain selon l'écart à la cible (proportionnel, lissé)."""
        if measured_mean is None:
            return current_gain
        self._history.append(measured_mean)
        if len(self._history) > self.history_size:
            self._history.pop(0)
        smoothed = float(np.mean(self._history)) if len(self._history) >= 2 else measured_mean

        deviation = self.mean_target - smoothed
        if abs(deviation) < self.mean_threshold:
            return current_gain
        if smoothed > 0.01:
            factor = float(np.clip(1.0 + deviation * 2.0, 0.5, 2.0))
        else:
            factor = 2.0   # très sombre → monter vite
        return float(np.clip(current_gain * factor, self.min_gain, self.max_gain))

    def reset(self) -> None:
        self._history = []


@dataclass
class AllSkyConfig:
    """Options AllSky (reprises de Rpicamera2 : mode gain, cible, tolérance,
    gain max, empilement, étirement, vidéo FPS, nettoyage des JPEG)."""
    interval_s: float = 30.0
    duration_s: float = 0.0          # 0 = jusqu'à l'arrêt
    gain_mode: str = "auto"          # auto (cible de luminosité) | fixed (gain courant)
    mean_target: float = 0.30        # luminosité moyenne visée (0-1)
    mean_threshold: float = 0.05     # tolérance autour de la cible
    max_gain: float = 64.0
    exposure_us: int = 0             # 0 = pose courante de la caméra
    stack_count: int = 1             # images moyennées par image de la séquence (bruit)
    stretch: bool = False            # étirement auto de chaque image (nuit plus lisible)
    save_fits: bool = False          # RAW linéaire en plus des JPEG
    video: bool = True               # assembler un MP4 en fin de séquence
    video_fps: int = 25
    cleanup_jpegs: bool = False      # supprimer les JPEG une fois la vidéo réussie
    timestamp: bool = True           # date/heure de prise incrustées dans chaque vue (JPEG → MP4)
    constellations: bool = True      # étalonnage astrométrique de la séance + ciel tracé sur la vidéo


def _stretch_bgr(img: np.ndarray) -> np.ndarray:
    """Étirement auto d'une image de nuit (percentiles 0,5-99,8 + gamma 0,6),
    commun aux trois canaux (couleurs conservées)."""
    f = img.astype(np.float32)
    lo, hi = np.percentile(f[::4, ::4], (0.5, 99.8))
    f = np.clip((f - lo) / max(hi - lo, 1e-6), 0, 1) ** 0.6
    return (f * 255).astype(np.uint8)


def assemble_video(session_dir: Path, out_path: Path, fps: int = 25,
                   cleanup: bool = False, sky: bool = False) -> dict:
    """Vidéo MP4 (H.264, yuv420p : lisible partout) des JPEG d'une session,
    dans l'ordre des noms (horodatés + index). sky : constellations, étoiles
    et objets tracés sur chaque vue à son heure, si la séance est étalonnée
    (étalonnage fait ici au besoin, séance passée comprise). Supprime les
    JPEG si demandé ET si la vidéo est bien écrite."""
    import subprocess

    jpgs = sorted(session_dir.glob("[0-9]*.jpg"))
    if len(jpgs) < 2:
        return {"ok": False, "error": f"{len(jpgs)} image(s) : rien à assembler"}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    enc = ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
           "-pix_fmt", "yuv420p", "-crf", "20", str(out_path)]
    overlay, sky_info = None, None
    if sky:
        from backend.astrometry import skycal, skyshot
        try:
            cal = skycal.ensure(session_dir)
        except skyshot.SolverUnavailable as e:
            cal, sky_info = None, f"plate solving indisponible : {e}"
        if cal:
            overlay = skycal.SkyOverlay(cal)
            sky_info = "ciel tracé"
        elif sky_info is None:
            sky_info = "séance non étalonnée (ciel non résolu) : vidéo sans tracé"
    try:
        if overlay is None:
            cmd = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(int(fps)),
                   "-pattern_type", "glob", "-i", str(session_dir / "[0-9]*.jpg"), *enc]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
            rc, err = r.returncode, r.stderr
        else:
            rc, err = _assemble_with_sky(jpgs, overlay, fps, enc)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ffmpeg : délai dépassé"}
    if rc != 0 or not out_path.exists():
        return {"ok": False, "error": (err or "ffmpeg en échec").strip()[-300:]}
    removed = 0
    if cleanup:
        for j in jpgs:
            j.unlink(missing_ok=True)
            removed += 1
    return {"ok": True, "frames": len(jpgs), "path": str(out_path), "removed_jpegs": removed,
            "seconds": round(len(jpgs) / max(int(fps), 1), 1), "sky": sky_info}


def _assemble_with_sky(jpgs: list[Path], overlay, fps: int, enc: list[str]) -> tuple[int, str]:
    """Vues décodées, ciel tracé à l'heure de chacune, envoyées brutes à ffmpeg."""
    import subprocess

    from backend.astrometry.skycal import frame_time

    first = cv2.imread(str(jpgs[0]))
    h, w = first.shape[:2]
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", f"{w}x{h}", "-framerate", str(int(fps)), "-i", "-", *enc]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for p in jpgs:
            img = cv2.imread(str(p))
            if img is None:
                continue
            if img.shape[:2] != (h, w):
                img = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
            overlay.draw(img, frame_time(p))
            proc.stdin.write(img.tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        return proc.wait(timeout=600), err
    except BrokenPipeError:
        err = proc.stderr.read().decode(errors="replace")
        return proc.wait(timeout=60) or 1, err
    except Exception:
        proc.kill()
        raise


class AllSkySession:
    """Timelapse non surveillé : réutilise TimelapseSession et ajoute
    l'auto-gain, l'empilement de N images, l'étirement et la vidéo finale."""

    def __init__(self, camera, config: AllSkyConfig | None = None, video_dir: Path | None = None):
        self.camera = camera
        self.config = cfg = config or AllSkyConfig()
        self.controller = AllskyMeanController(mean_target=cfg.mean_target,
                                               mean_threshold=cfg.mean_threshold,
                                               max_gain=min(cfg.max_gain, getattr(camera, "gain_max", camera.profile.gain_max)))
        self._gain = float(getattr(camera, "gain", 1.0))
        tl = TimelapseConfig(interval_s=cfg.interval_s, duration_s=cfg.duration_s,
                             save_jpeg=True, save_fits=cfg.save_fits)
        self.session = TimelapseSession(camera, tl)
        self.session.before_capture = self._adjust_gain
        self.session.jpeg_provider = self._make_jpeg
        self.session.on_finish = self._finish
        self.video_dir = video_dir
        self.video: dict | None = None    # état de l'assemblage vidéo
        self.last_mean: float | None = None
        self.skycal = None                # LiveCalibrator de la séance (option constellations)

    def _adjust_gain(self, session: TimelapseSession) -> None:
        if self.config.gain_mode != "auto" or self.last_mean is None:
            return
        new_gain = self.controller.update(self._gain, self.last_mean)
        if abs(new_gain - self._gain) > 1e-3:
            self.camera.set_gain(new_gain)
            self._gain = new_gain
            log.debug("[AllSky] gain → %.1f (moyenne %.3f, cible %.2f)",
                      new_gain, self.last_mean, self.controller.mean_target)

    def _make_jpeg(self) -> bytes:
        """N images ISP moyennées → mesure de luminosité (avant étirement,
        pour la régulation) → étirement éventuel → JPEG."""
        n = max(1, int(self.config.stack_count))
        t_shot = time.time()   # heure de la vue = début de sa 1re pose
        acc = None
        for _ in range(n):
            f = self.camera.capture_frame().astype(np.float32)
            acc = f if acc is None else acc + f
        img = np.clip(acc / n, 0, 255).astype(np.uint8)
        self.last_mean = self.controller.measure_mean(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
        if self.config.stretch:
            img = _stretch_bgr(img)
        if self.config.constellations:
            self._calibrate(img, t_shot)
        if self.config.timestamp:
            draw_timestamp(img, t_shot)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.session.config.jpeg_quality])
        return buf.tobytes()

    def _calibrate(self, img: np.ndarray, t: float) -> None:
        """Vue propre (avant l'heure incrustée) → étalonnage de la séance en
        arrière-plan, jusqu'à réussir (voir skycal.LiveCalibrator)."""
        st = self.session.state
        if not st.session_dir:
            return
        try:
            from backend.astrometry import skycal
            d = Path(st.session_dir)
            if self.skycal is None or self.skycal.session_dir != d:
                self.skycal = skycal.LiveCalibrator(d)
            self.skycal.on_frame(st.frame_count, img, t)
        except Exception:
            log.exception("[AllSky] étalonnage")

    def _finish(self, session: TimelapseSession) -> None:
        if not self.config.video or self.video_dir is None:
            return
        sid = session.state.session_id
        self.video = {"running": True}
        out = self.video_dir / f"allsky_{sid}.mp4"
        self.video = {"running": False, **assemble_video(Path(session.state.session_dir), out,
                                                          self.config.video_fps, self.config.cleanup_jpegs,
                                                          sky=self.config.constellations)}
        log.info("[AllSky] vidéo : %s", self.video)

    def start(self):
        self.controller.reset()
        if self.config.exposure_us:
            self.camera.set_exposure_us(self.config.exposure_us)
        return self.session.start()

    def stop(self) -> None:
        self.session.stop()

    @property
    def state(self):
        return self.session.state

    @property
    def gain(self) -> float:
        return self._gain

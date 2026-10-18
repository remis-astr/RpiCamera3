"""Contrôleur de mise en station d'une table équatoriale (Polar Align).

Seule fonction « MiniCam » portée nativement (ni le MiniCam ni la M8S ne
mesurent l'axe polaire physique). Déroulé, comme dans Rpicamera2 :

  1. SETUP      : lieu, optique de la caméra de résolution, nombre de poses.
  2. CAPTURING  : la table est déplacée d'une position à l'autre (tube
                  bloqué) ; à chaque position on capture une image et ASTAP
                  la résout → (RA, Dec). Après N poses, l'axe de rotation de
                  la table est l'axe du cercle décrit (polar_align.compute_axis).
  3. RESULT     : écart ΔAlt/ΔAz de l'axe au pôle + sens de correction.
  4. LIVE       : réglage des pieds en direct via l'IMU du MiniCam (écart à
                  l'orientation cible calculée depuis la dernière pose).
  5. VERIFY     : nouveau cycle de poses pour vérifier.

Images : MiniCam (champ large, défaut) ou preview de la caméra principale.
Horloge : le calcul dépend de l'heure UTC (temps sidéral) ; sans NTP sur le
terrain, l'UI envoie l'heure du navigateur et on applique le décalage.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np

from backend.modes.minicam.imu_client import IMUClient
from backend.modes.minicam.platesolve import PlateSolver
from backend.modes.minicam.polar_align import (Capture, Phase, PolarAlignmentState,
                                               compute_axis, compute_target_imu_state,
                                               direction_hint, imu_state_from_quaternion,
                                               live_deviation, polaris_hour_angle_deg,
                                               polaris_position)

log = logging.getLogger(__name__)

TABLE_TRAVEL_DEG = 14.0   # course utile d'une table équatoriale 3 pieds

DEFAULT_SETTINGS = {
    "lat": 47.312, "lon": 0.482,        # repris de Rpicamera2
    "source": "minicam",                # minicam | camera
    "n_captures": 3,
    "minicam_focal_mm": 176.0, "minicam_pixel_um": 2.9, "minicam_max_stars": 50,
    "camera_focal_mm": 1200.0, "camera_pixel_um": 2.9, "camera_max_stars": 500,
}


class PolarController:
    def __init__(self, settings_path: Path, minicam_url_getter=None,
                 preview_getter=None, camera_binned_getter=None):
        self._settings_path = Path(settings_path)
        self.settings = dict(DEFAULT_SETTINGS)
        self._load()
        self._minicam_url_getter = minicam_url_getter      # → (base_url, frame_path) | None
        self._preview_getter = preview_getter              # → dernier JPEG preview
        self._camera_binned_getter = camera_binned_getter  # → bool (pixel ×2 en binning)
        self.state = PolarAlignmentState()
        self.state.n_captures = int(self.settings["n_captures"])
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.solving = False
        self.error = ""
        self.last_solve: dict | None = None
        self.clock_offset_s = 0.0      # heure navigateur − heure système
        self._imu: IMUClient | None = None

    # ── Réglages (persistés) ─────────────────────────────────────────────
    def _load(self) -> None:
        try:
            self.settings.update(json.loads(self._settings_path.read_text()))
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("Réglages Polar illisibles (%s)", self._settings_path)

    def update_settings(self, **kwargs) -> dict:
        for k, v in kwargs.items():
            if k in DEFAULT_SETTINGS and v is not None:
                self.settings[k] = v
        self.state.n_captures = int(self.settings["n_captures"])
        try:
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            self._settings_path.write_text(json.dumps(self.settings, indent=1))
        except OSError:
            log.exception("Sauvegarde des réglages Polar impossible")
        return dict(self.settings)

    def set_clock(self, utc_ms: float) -> float:
        """Recale l'heure de calcul sur celle du navigateur (téléphone)."""
        self.clock_offset_s = utc_ms / 1000.0 - time.time()
        return self.clock_offset_s

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=self.clock_offset_s)

    # ── IMU ──────────────────────────────────────────────────────────────
    def _imu_host(self) -> str | None:
        src = self._minicam_url_getter() if self._minicam_url_getter else None
        if not src:
            return None
        return src[0].split("://", 1)[-1]

    def _ensure_imu(self) -> None:
        host = self._imu_host()
        if host is None:
            return
        if self._imu is None or self._imu.host != host:
            if self._imu is not None:
                self._imu.stop()
            self._imu = IMUClient(host)
            self._imu.start()

    def _imu_state(self):
        if self._imu is None or not self._imu.connected:
            return None
        q, ts = self._imu.get()
        return imu_state_from_quaternion(q, ts / 1000.0)

    # ── Cycle ────────────────────────────────────────────────────────────
    def start_cycle(self, verify: bool = False) -> None:
        with self._lock:
            self.state.reset_cycle()
            self.state.n_captures = int(self.settings["n_captures"])
            self.state.is_verify = verify
            self.state.phase = Phase.VERIFY if verify else Phase.CAPTURING
            self.error = ""
        self._ensure_imu()

    def cancel(self) -> None:
        with self._lock:
            self.state.reset_cycle()
            self.state.phase = Phase.SETUP
            self.error = ""

    def set_phase(self, name: str) -> None:
        phase = {"setup": Phase.SETUP, "result": Phase.RESULT, "live": Phase.LIVE_ALT}[name]
        if phase in (Phase.RESULT, Phase.LIVE_ALT) and self.state.result is None:
            raise RuntimeError("aucun résultat")
        self.state.phase = phase
        if phase == Phase.LIVE_ALT:
            self._ensure_imu()

    def capture(self) -> None:
        if self.solving:
            raise RuntimeError("résolution déjà en cours")
        if self.state.phase not in (Phase.CAPTURING, Phase.VERIFY):
            raise RuntimeError("pas de cycle de poses en cours")
        self.solving = True
        self.error = ""
        self._thread = threading.Thread(target=self._capture_worker, daemon=True, name="polar-solve")
        self._thread.start()

    def _grab(self) -> np.ndarray:
        """Image à résoudre (BGR uint8) depuis la source choisie."""
        if self.settings["source"] == "camera":
            # La preview ne capture que si on la demande : le 1er appel la
            # réveille, l'image d'avant peut dater de plusieurs minutes →
            # on attend une image fraîche avant de résoudre.
            old = self._preview_getter() if self._preview_getter else None
            jpeg = old
            for _ in range(30):
                time.sleep(0.1)
                jpeg = self._preview_getter()
                if jpeg is not None and jpeg is not old:
                    break
            if jpeg is None:
                raise RuntimeError("pas d'image de la caméra principale")
        else:
            src = self._minicam_url_getter() if self._minicam_url_getter else None
            if not src:
                raise RuntimeError("MiniCam non configuré (minicam.address)")
            base, frame_path = src
            with urllib.request.urlopen(base + frame_path, timeout=8.0) as resp:
                jpeg = resp.read()
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError("image illisible")
        return img

    def _optics(self) -> tuple[float, float, int]:
        s = self.settings
        if s["source"] == "camera":
            pixel = float(s["camera_pixel_um"])
            if self._camera_binned_getter and self._camera_binned_getter():
                pixel *= 2.0   # binning 2×2 : pixel effectif doublé
            return float(s["camera_focal_mm"]), pixel, int(s["camera_max_stars"])
        return float(s["minicam_focal_mm"]), float(s["minicam_pixel_um"]), int(s["minicam_max_stars"])

    def _solve(self, img: np.ndarray):
        focal, pixel, stars = self._optics()
        solver = PlateSolver(pixel_size_um=pixel, max_stars=stars, timeout_s=60.0)
        # Après la 1re pose la table n'a tourné que de quelques degrés :
        # indice de position → résolution en ~1 s au lieu d'une recherche
        # sur tout le ciel.
        prev = self.state.captures[-1] if self.state.captures else None
        if prev is not None:
            return solver.solve(img, focal, hint_ra=prev.ra_deg, hint_dec=prev.dec_deg,
                                hint_radius_deg=TABLE_TRAVEL_DEG + 6.0)
        return solver.solve(img, focal)

    def _capture_worker(self) -> None:
        try:
            img = self._grab()
            res = self._solve(img)
            self.last_solve = res.as_dict()
            if not res.success:
                self.error = res.error or "résolution échouée"
                return
            self.add_solved(res.ra_deg, res.dec_deg)
        except Exception as exc:
            log.exception("Pose de mise en station en échec")
            self.error = str(exc)
        finally:
            self.solving = False

    def add_solved(self, ra_deg: float, dec_deg: float, t_utc: datetime | None = None) -> None:
        """Enregistre une pose résolue (+ orientation IMU du moment, qui
        devient la référence du réglage en direct). Aussi utilisé par les
        tests ou un solveur externe."""
        imu_s = self._imu_state()
        with self._lock:
            self.state.add_capture(Capture(ra_deg=ra_deg, dec_deg=dec_deg,
                                           timestamp_utc=t_utc or self.now_utc(),
                                           imu_state=imu_s))
            if imu_s is not None:
                self.state.imu_reference = imu_s
            if self.state.is_cycle_complete():
                self._finish_cycle()

    def _finish_cycle(self) -> None:
        s = self.settings
        result = compute_axis(self.state.captures, float(s["lat"]), float(s["lon"]))
        self.state.result = result
        self.state.history.append(result)
        self.state.target_imu = (compute_target_imu_state(result, self.state.imu_reference)
                                 if self.state.imu_reference is not None else None)
        self.state.phase = Phase.RESULT

    def shutdown(self) -> None:
        if self._imu is not None:
            self._imu.stop()

    # ── État pour l'UI ───────────────────────────────────────────────────
    @staticmethod
    def _result_dict(r) -> dict:
        d = asdict(r)
        d["timestamp"] = r.timestamp.isoformat()
        d["alt_hint"], d["az_hint"] = direction_hint(r.delta_az_arcmin, r.delta_alt_arcmin)
        return d

    def status(self) -> dict:
        st = self.state
        now = self.now_utc()
        live = None
        imu_s = self._imu_state()
        if st.target_imu is not None and imu_s is not None:
            dev = live_deviation(imu_s, st.target_imu)
            live = {"delta_alt_arcmin": round(dev.delta_alt_arcmin, 2),
                    "delta_az_arcmin": round(dev.delta_az_arcmin, 2)}
        _, polaris_dec = polaris_position(now)
        done = len(st.captures)
        step = TABLE_TRAVEL_DEG / max(1, st.n_captures - 1)
        focal, pixel, _ = self._optics()
        return {
            "phase": st.phase.name.lower(), "is_verify": st.is_verify,
            "n_captures": st.n_captures, "done": done, "step_deg": round(step, 1),
            "captures": [{"ra": round(c.ra_deg, 4), "dec": round(c.dec_deg, 4),
                          "t": c.timestamp_utc.isoformat(), "imu": c.imu_state is not None}
                         for c in st.captures],
            "solving": self.solving, "error": self.error, "last_solve": self.last_solve,
            "result": None if st.result is None else self._result_dict(st.result),
            "history": [self._result_dict(r) for r in st.history[:-1]],
            "imu": {"configured": self._imu_host() is not None,
                    "connected": self._imu is not None and self._imu.connected,
                    "has_target": st.target_imu is not None},
            "live": live,
            "polaris": {"ha_deg": round(polaris_hour_angle_deg(now, float(self.settings["lon"])), 3),
                        "rho_arcmin": round((90.0 - polaris_dec) * 60.0, 2)},
            "clock": {"utc": now.isoformat(timespec="seconds"),
                      "offset_s": round(self.clock_offset_s, 1)},
            "optics": {"focal_mm": focal, "pixel_um": pixel,
                       "scale_arcsec": round(206.265 * pixel / focal, 2)},
            "settings": dict(self.settings),
        }

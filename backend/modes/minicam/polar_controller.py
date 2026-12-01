"""Contrôleur de mise en station d'une table équatoriale ou d'une monture
équatoriale (Polar Align).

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
  4'. ADJUST    : réglage sur l'image : support à l'arrêt (table arrêtée,
                  suivi de la monture coupé), plate solving en boucle ; le
                  déplacement du champ depuis l'image de référence donne la
                  rotation faite aux vis, donc l'erreur restante, affichée en
                  flèches sur l'image (polar_align.measure_knobs).
  5. VERIFY     : nouveau cycle de poses pour vérifier.

Support : table (course ~14°, déplacée à la main) ou monture équatoriale
(axe AD tourné de l'amplitude réglée, 30° par défaut : plus d'amplitude,
meilleure précision). Le calcul est le même : l'axe AD est l'axe du cercle
décrit. Monture + « rotation automatique » : le cycle s'enchaîne seul,
l'axe AD étant tourné par le M8S entre les poses (ra_rotator, raquette du
M8S en boucle fermée sur l'AD lue sur la monture, déclinaison inchangée).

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
                                               axis_errors, axis_vector, compute_axis,
                                               compute_target_imu_state, correction_needed,
                                               direction_hint, imu_state_from_quaternion,
                                               knob_geometry, knob_rotation, live_deviation,
                                               local_to_radec, measure_knobs, pixel_to_sky,
                                               polaris_hour_angle_deg, polaris_position,
                                               radec_to_local, sky_to_pixel)

log = logging.getLogger(__name__)

TABLE_TRAVEL_DEG = 14.0   # course utile d'une table équatoriale 3 pieds

DEFAULT_SETTINGS = {
    "lat": 47.312, "lon": 0.482,        # repris de Rpicamera2
    "source": "minicam",                # minicam | camera
    "n_captures": 3,
    "minicam_focal_mm": 176.0, "minicam_pixel_um": 2.9, "minicam_max_stars": 50,
    "camera_focal_mm": 1200.0, "camera_pixel_um": 2.9, "camera_max_stars": 500,
    "support": "table",                 # table | mount (monture équatoriale)
    "mount_travel_deg": 30.0,           # monture : rotation AD totale du cycle
    "mount_dir": "w",                   # monture : sens de rotation AD (w | e)
    "mount_auto": True,                 # monture : rotation par le M8S entre les poses
}


class PolarController:
    def __init__(self, settings_path: Path, minicam_url_getter=None,
                 preview_getter=None, camera_binned_getter=None, ra_rotator=None,
                 mount_tracking=None, mount_goto=None):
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
        self._ra_rotator = ra_rotator   # (deg, sens, abort, progress) → ° parcourus
        self._mount_tracking = mount_tracking   # (None → état du suivi | bool → le règle)
        self._mount_goto = mount_goto           # (ra_deg, dec_deg, abort) → GoTo terminé
        # Réglage sur l'image
        self._adj_thread: threading.Thread | None = None
        self._adj_stop = threading.Event()
        self._adj_jpeg: bytes | None = None
        self._track_restore = False
        self.adjust: dict = {}
        self.geometry: dict | None = None     # efficacité des vis au dernier pointage du cycle
        self.goto_state = ""
        self._abort = threading.Event()
        self._auto_thread: threading.Thread | None = None
        self.auto_stage = ""           # "" | rotation | pose
        self.auto_progress = 0.0       # ° de rotation faits (étape en cours)
        self._need_rotate = False      # une pose réussie attend sa rotation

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

    # ── Support ──────────────────────────────────────────────────────────
    @property
    def is_mount(self) -> bool:
        return self.settings.get("support") == "mount"

    def travel_deg(self) -> float:
        return float(self.settings["mount_travel_deg"]) if self.is_mount else TABLE_TRAVEL_DEG

    def step_deg(self) -> float:
        return self.travel_deg() / max(1, self.state.n_captures - 1)

    def auto_enabled(self) -> bool:
        return self.is_mount and bool(self.settings.get("mount_auto")) and self._ra_rotator is not None

    @property
    def auto_running(self) -> bool:
        return self._auto_thread is not None and self._auto_thread.is_alive()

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
        if self.auto_running or self.solving:
            raise RuntimeError("cycle en cours : Annuler d'abord")
        self.stop_adjust()
        with self._lock:
            self.state.reset_cycle()
            self.state.n_captures = int(self.settings["n_captures"])
            self.state.is_verify = verify
            self.state.phase = Phase.VERIFY if verify else Phase.CAPTURING
            self.error = ""
        self._need_rotate = False
        self._ensure_imu()
        if self.auto_enabled():
            self.resume_auto()

    def resume_auto(self) -> None:
        """Monture : enchaîne seul rotation AD → pose jusqu'à la fin du cycle
        (aussi pour reprendre après une pose non résolue)."""
        if not self.auto_enabled():
            raise RuntimeError("rotation automatique indisponible (support monture + M8S)")
        if self.state.phase not in (Phase.CAPTURING, Phase.VERIFY):
            raise RuntimeError("pas de cycle de poses en cours")
        if self.auto_running or self.solving:
            raise RuntimeError("déjà en cours")
        self._abort.clear()
        self.error = ""
        self._auto_thread = threading.Thread(target=self._auto_worker, daemon=True, name="polar-auto")
        self._auto_thread.start()

    def _auto_worker(self) -> None:
        try:
            while self.state.phase in (Phase.CAPTURING, Phase.VERIFY) and not self._abort.is_set():
                if self._need_rotate:
                    self.auto_stage, self.auto_progress = "rotation", 0.0
                    s = self.settings
                    self._ra_rotator(self.step_deg(), s["mount_dir"], self._abort,
                                     lambda d: setattr(self, "auto_progress", d))
                    self._need_rotate = False
                if self._abort.is_set():
                    break
                self.auto_stage = "pose"
                self.error = ""
                self.solving = True
                self._capture_worker()        # remet solving à False
                if self.error:
                    break                    # pose non résolue : « Reprendre » la refait
        except Exception as exc:
            if not self._abort.is_set():
                log.exception("Cycle automatique de mise en station en échec")
                self.error = str(exc)
        finally:
            self.auto_stage, self.auto_progress = "", 0.0

    def cancel(self) -> None:
        self.stop_adjust()
        self._abort.set()
        self._need_rotate = False
        with self._lock:
            self.state.reset_cycle()
            self.state.phase = Phase.SETUP
            self.error = ""

    def set_phase(self, name: str) -> None:
        phase = {"setup": Phase.SETUP, "result": Phase.RESULT, "live": Phase.LIVE_ALT,
                 "adjust": Phase.ADJUST}[name]
        if phase in (Phase.RESULT, Phase.LIVE_ALT, Phase.ADJUST) and self.state.result is None:
            raise RuntimeError("aucun résultat")
        if phase == Phase.ADJUST:
            self.start_adjust()
            return
        self.stop_adjust()
        self.state.phase = phase
        if phase == Phase.LIVE_ALT:
            self._ensure_imu()

    def capture(self) -> None:
        if self.solving:
            raise RuntimeError("résolution déjà en cours")
        if self.state.phase not in (Phase.CAPTURING, Phase.VERIFY):
            raise RuntimeError("pas de cycle de poses en cours")
        if self.auto_running:
            raise RuntimeError("cycle automatique en cours")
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
                                hint_radius_deg=self.travel_deg() + 6.0)
        return solver.solve(img, focal)

    def _capture_worker(self) -> None:
        try:
            img = self._grab()
            res = self._solve(img)
            self.last_solve = res.as_dict()
            if not res.success:
                self.error = res.error or "résolution échouée"
                return
            if self.state.phase not in (Phase.CAPTURING, Phase.VERIFY):
                return                       # cycle annulé pendant la résolution
            self.add_solved(res.ra_deg, res.dec_deg)
            self._need_rotate = True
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
        last = self.state.captures[-1]
        self.geometry = knob_geometry(radec_to_local(last.ra_deg, last.dec_deg, last.timestamp_utc,
                                                     float(s["lat"]), float(s["lon"])))
        self.state.phase = Phase.RESULT

    # ── Réglage sur l'image ──────────────────────────────────────────────
    def start_adjust(self) -> None:
        if self.state.result is None:
            raise RuntimeError("aucun résultat")
        if self.auto_running or self.solving:
            raise RuntimeError("cycle en cours")
        if self._adj_thread is not None and self._adj_thread.is_alive():
            self.state.phase = Phase.ADJUST
            return
        self._adj_stop.clear()
        self._adj_jpeg = None
        self.adjust = {"ref": False, "solves": 0, "error": "", "tracking": ""}
        self.state.phase = Phase.ADJUST
        self._adj_thread = threading.Thread(target=self._adjust_worker, daemon=True, name="polar-adjust")
        self._adj_thread.start()

    def stop_adjust(self) -> None:
        self._adj_stop.set()
        t = self._adj_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=70)
        self._adj_thread = None
        self._restore_tracking()

    def _stop_tracking(self) -> None:
        """Monture : le champ ne doit bouger que par les vis → suivi coupé
        pendant le réglage (rétabli en sortant). Table : arrêtée par l'utilisateur."""
        if not self.is_mount:
            return
        if self._mount_tracking is None:
            self.adjust["tracking"] = "manual"
            return
        try:
            if self._mount_tracking(None):
                self._mount_tracking(False)
                self._track_restore = True
                self.adjust["tracking"] = "stopped"
            else:
                self.adjust["tracking"] = "off"
        except Exception as exc:
            log.warning("Suivi de la monture non coupé : %s", exc)
            self.adjust["tracking"] = "manual"

    def _restore_tracking(self) -> None:
        if self._track_restore and self._mount_tracking is not None:
            try:
                self._mount_tracking(True)
            except Exception as exc:
                log.warning("Suivi de la monture non rétabli : %s", exc)
        self._track_restore = False

    def _adjust_worker(self) -> None:
        s = self.settings
        lat, lon = float(s["lat"]), float(s["lon"])
        axis0 = axis_vector(self.state.result)
        ref = None
        hint = (self.state.captures[-1].ra_deg, self.state.captures[-1].dec_deg) if self.state.captures else None
        self._stop_tracking()
        if self.adjust.get("tracking") == "stopped":
            time.sleep(2.0)   # la monture s'immobilise
        while not self._adj_stop.is_set():
            t0 = time.perf_counter()
            try:
                t_img = self.now_utc()
                img = self._grab()
                focal, pixel, stars = self._optics()
                solver = PlateSolver(pixel_size_um=pixel, max_stars=stars, timeout_s=30.0)
                res = (solver.solve(img, focal, hint_ra=hint[0], hint_dec=hint[1], hint_radius_deg=10.0)
                       if hint else solver.solve(img, focal))
                if self._adj_stop.is_set():
                    break
                if not res.success or res.wcs is None:
                    self.adjust["error"] = res.error or "résolution échouée"
                    time.sleep(1.0)
                    continue
                hint = (res.ra_deg, res.dec_deg)
                c = radec_to_local(res.ra_deg, res.dec_deg, t_img, lat, lon)
                if ref is None:
                    geo = knob_geometry(c)
                    self.adjust["geometry"] = geo
                    if not geo["ok"]:
                        # Les deux vis y déplacent le champ dans la même direction :
                        # leur rotation n'est pas mesurable, les valeurs seraient fausses
                        self.adjust["error"] = ("champ défavorable : "
                                                + ("la vis de hauteur" if geo["alt"] < geo["az"] else "la vis d'azimut")
                                                + " n'y déplace presque pas les étoiles")
                        self.adjust["blocked"] = True
                        break
                    ref = c
                d_alt_k, d_az_k = measure_knobs(ref, c)
                axis = knob_rotation(d_alt_k, d_az_k) @ axis0
                e_alt, e_az, total = axis_errors(axis, lat)
                need = correction_needed(axis, lat)
                hints = self._hints(e_alt, e_az)
                self._adj_jpeg = self._draw_adjust(img, res.wcs, t_img, need, (e_alt, e_az, total), hints)
                self.adjust.update({
                    "ref": True, "error": "", "solves": self.adjust["solves"] + 1,
                    "delta_alt_arcmin": round(e_alt, 2), "delta_az_arcmin": round(e_az, 2),
                    "total_arcmin": round(total, 2), "alt_hint": hints[0], "az_hint": hints[1],
                    "turned_alt_arcmin": round(d_alt_k * 60, 1), "turned_az_arcmin": round(d_az_k * 60, 1),
                    "cycle_s": round(time.perf_counter() - t0, 1)})
            except Exception as exc:
                log.exception("Réglage sur l'image : pose en échec")
                self.adjust["error"] = str(exc)
                if self._adj_stop.wait(2.0):
                    break

    def _draw_adjust(self, img, wcs, t, need, errs, hints) -> bytes | None:
        """Image résolue + étoile repère (la plus brillante près du centre),
        cible où elle doit arriver une fois les vis tournées, et les deux
        composantes : vis de hauteur, vis d'azimut."""
        s = self.settings
        lat, lon = float(s["lat"]), float(s["lon"])
        h, w = img.shape[:2]
        out = img.copy()
        u = max(1, round(w / 900))   # épaisseurs et textes à l'échelle de l'image
        gray = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (0, 0), 1.5)
        y0, y1, x0, x1 = h // 4, 3 * h // 4, w // 4, 3 * w // 4
        _, mx, _, loc = cv2.minMaxLoc(gray[y0:y1, x0:x1])
        star = (loc[0] + x0, loc[1] + y0) if mx > np.median(gray) + 25 else (w // 2, h // 2)
        ra, dec = pixel_to_sky(star[0], star[1], wcs)
        sv = radec_to_local(ra, dec, t, lat, lon)

        def target(d_alt, d_az):
            # Le support tourne de R : l'étoile (fixe) apparaît là où R⁻¹·s était
            v = knob_rotation(d_alt, d_az).T @ sv
            return sky_to_pixel(*local_to_radec(v, t, lat, lon), wcs)

        def clip(p):
            # Cible hors champ : flèche arrêtée au bord, dans la bonne direction
            if p is None:
                return None
            dx, dy = p[0] - star[0], p[1] - star[1]
            fx = min(1.0, (w - 8 - star[0]) / dx) if dx > 0 else min(1.0, (star[0] - 8) / -dx) if dx < 0 else 1.0
            fy = min(1.0, (h - 8 - star[1]) / dy) if dy > 0 else min(1.0, (star[1] - 8) / -dy) if dy < 0 else 1.0
            k = max(0.0, min(fx, fy))
            return (int(round(star[0] + dx * k)), int(round(star[1] + dy * k))), k < 1.0

        e_alt, e_az, total = errs
        col = (100, 200, 60) if total < 5 else (50, 150, 220) if total < 15 else (70, 70, 220)   # BGR
        font = cv2.FONT_HERSHEY_SIMPLEX
        for (d_alt, d_az), c, label in (((need[0], 0.0), (255, 200, 0), f"hauteur {e_alt:+.1f}'"),
                                        ((0.0, need[1]), (255, 0, 200), f"azimut {e_az:+.1f}'")):   # BGR
            r = clip(target(d_alt, d_az))
            if r and abs(d_alt) + abs(d_az) > 1 / 600:
                p, cut = r
                cv2.arrowedLine(out, star, p, c, 2 * u, cv2.LINE_AA, tipLength=0.08)
                cv2.putText(out, label + (" (hors champ)" if cut else ""), (p[0] + 6 * u, p[1] - 6 * u),
                            font, 0.5 * u, c, u, cv2.LINE_AA)
        r = clip(target(*need))
        if r:
            p, _ = r
            cv2.circle(out, p, 14 * u, col, 2 * u, cv2.LINE_AA)
            cv2.drawMarker(out, p, col, cv2.MARKER_CROSS, 40 * u, u, cv2.LINE_AA)
        cv2.circle(out, star, 10 * u, (255, 255, 255), u, cv2.LINE_AA)
        lines = [(f"Erreur restante {total:.1f}'", col[::-1]),
                 (f"Hauteur {e_alt:+.1f}'  {hints[0]}", (0, 200, 255)),
                 (f"Azimut {e_az:+.1f}'  {hints[1]}", (200, 0, 255)),
                 ("Amener l'étoile cerclée dans la cible", (240, 240, 240))]
        from PIL import Image, ImageDraw

        from backend.astrometry.skycal import _font
        pil = Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))
        dr = ImageDraw.Draw(pil)
        f = _font(16 * u)
        for i, (txt, rgb) in enumerate(lines):
            dr.text((10 * u, (8 + 22 * i) * u), txt, font=f, fill=rgb, stroke_width=3 * u, stroke_fill=(0, 0, 0))
        out = cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return buf.tobytes() if ok else None

    def adjust_jpeg(self) -> bytes | None:
        return self._adj_jpeg

    def goto_pole(self) -> None:
        """Monture + M8S : GoTo vers la Polaire (vis efficaces toutes deux)."""
        if self._mount_goto is None or not self.is_mount:
            raise RuntimeError("GoTo réservé à la monture pilotée par le M8S")
        if self.goto_state == "running":
            raise RuntimeError("GoTo déjà en cours")
        self.stop_adjust()
        self.state.phase = Phase.RESULT
        ra, dec = polaris_position(self.now_utc())
        self.goto_state = "running"

        def run():
            try:
                self._mount_goto(ra, dec, self._abort)
                self.goto_state = "done"
            except Exception as exc:
                log.warning("GoTo Polaire : %s", exc)
                self.goto_state = f"erreur : {exc}"
        self._abort.clear()
        threading.Thread(target=run, daemon=True, name="polar-goto").start()

    def shutdown(self) -> None:
        self.stop_adjust()
        if self._imu is not None:
            self._imu.stop()

    # ── État pour l'UI ───────────────────────────────────────────────────
    def _result_dict(self, r) -> dict:
        d = asdict(r)
        d["timestamp"] = r.timestamp.isoformat()
        d["alt_hint"], d["az_hint"] = self._hints(r.delta_alt_arcmin, r.delta_az_arcmin)
        return d

    def _hints(self, d_alt: float, d_az: float) -> tuple[str, str]:
        if self.is_mount:   # vis de réglage de la monture plutôt que pieds de la table
            return (("↓ Baisser l'axe polaire" if d_alt > 0 else "↑ Lever l'axe polaire") + " (vis de hauteur)",
                    ("← Tourner l'axe vers l'Ouest" if d_az > 0 else "→ Tourner l'axe vers l'Est") + " (vis d'azimut)")
        return direction_hint(d_az, d_alt)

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
        step = self.step_deg()
        focal, pixel, _ = self._optics()
        return {
            "phase": st.phase.name.lower(), "is_verify": st.is_verify,
            "n_captures": st.n_captures, "done": done, "step_deg": round(step, 1),
            "captures": [{"ra": round(c.ra_deg, 4), "dec": round(c.dec_deg, 4),
                          "t": c.timestamp_utc.isoformat(), "imu": c.imu_state is not None}
                         for c in st.captures],
            "solving": self.solving, "error": self.error, "last_solve": self.last_solve,
            "support": "mount" if self.is_mount else "table", "travel_deg": round(self.travel_deg(), 1),
            "auto": {"enabled": self.auto_enabled(), "running": self.auto_running,
                     "stage": self.auto_stage, "progress_deg": round(self.auto_progress, 1)},
            "result": None if st.result is None else self._result_dict(st.result),
            "history": [self._result_dict(r) for r in st.history[:-1]],
            "imu": {"configured": self._imu_host() is not None,
                    "connected": self._imu is not None and self._imu.connected,
                    "has_target": st.target_imu is not None},
            "live": live,
            "adjust": dict(self.adjust) if st.phase == Phase.ADJUST else None,
            "geometry": self.geometry,
            "goto": {"available": self.is_mount and self._mount_goto is not None, "state": self.goto_state},
            "polaris": {"ha_deg": round(polaris_hour_angle_deg(now, float(self.settings["lon"])), 3),
                        "rho_arcmin": round((90.0 - polaris_dec) * 60.0, 2)},
            "clock": {"utc": now.isoformat(timespec="seconds"),
                      "offset_s": round(self.clock_offset_s, 1)},
            "optics": {"focal_mm": focal, "pixel_um": pixel,
                       "scale_arcsec": round(206.265 * pixel / focal, 2)},
            "settings": dict(self.settings),
        }

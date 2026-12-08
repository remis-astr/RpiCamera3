"""Wrapper générique picamera2, piloté par un SensorProfile.

Une seule classe pour tous les capteurs : la différence entre IMX585 et
IMX327 n'est que de la donnée (voir sensors.py), pas du code. open() ne
lève jamais côté serveur HTTP — un échec capteur (mauvais capteur branché,
driver absent, erreur d'allocation CMA transitoire) ne doit pas empêcher
l'API de démarrer : l'UI doit rester joignable pour diagnostiquer/changer
de capteur.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace

from backend.camera import sensor_ctrl
from backend.camera.sensors import RawMode, SensorProfile, bits_from_format, get_sensor_profile

log = logging.getLogger(__name__)


@dataclass
class FrameMeta:
    """Métadonnées d'une frame RAW brute, calquées sur les en-têtes
    X-* attendues par m8s-ctrl pour /guide/frame (voir routes_guide.py)."""
    width: int
    height: int
    stride: int
    bits: int
    bayer: str
    raw_mode: str
    binned: bool
    sensor: str
    exposure_us: int
    gain: float
    sensor_timestamp_ns: int
    wall_time: float
    hcg: bool = False
    # e- par ADU aux bits du capteur (vraies valeurs, binning compris) ; None = inconnu
    e_per_unit: float | None = None


# Réglages ISP : défaut, minimum, maximum (contrôles libcamera de même nom)
ISP_DEFAULTS = {"contrast": 1.0, "sharpness": 1.0, "saturation": 1.0, "brightness": 0.0, "noise_reduction": 1}
ISP_RANGES = {"contrast": (0.0, 32.0), "sharpness": (0.0, 16.0), "saturation": (0.0, 32.0),
              "brightness": (-1.0, 1.0), "noise_reduction": (0, 3)}
_ISP_CTRL = {"contrast": "Contrast", "sharpness": "Sharpness", "saturation": "Saturation",
             "brightness": "Brightness", "noise_reduction": "NoiseReductionMode"}


class CameraController:
    def __init__(self, sensor_name: str, raw_mode_name: str | None = None,
                 gain: float = 1.0, exposure_us: int = 100_000) -> None:
        self.profile: SensorProfile = get_sensor_profile(sensor_name)
        self.raw_mode: str = raw_mode_name or self.profile.raw_modes[0].name
        self._picam2 = None
        self._raw_stride: int | None = None
        # Réglages courants, gardés ici pour les rapporter (statut /ws/control
        # des pages Multicam) et les réappliquer après un changement de mode.
        self.gain: float = gain
        self.exposure_us: int = int(exposure_us)
        self.wb_red: float = 1.0
        self.wb_blue: float = 1.0
        # Décalage de la fenêtre des modes crop depuis le centre de la
        # matrice (px natifs) — gardé d'un mode crop à l'autre.
        self.crop_offset: tuple[int, int] = (0, 0)
        # Taille courante du mode roi (fenêtre libre) et lecture rapide des
        # crops ; roi_available dit si le driver a les contrôles voulus.
        roi = next((m for m in self.profile.raw_modes if m.roi), None)
        self.roi_size: tuple[int, int] = roi.size if roi else (0, 0)
        self.crop_fast: bool = False
        self.roi_available: bool = False
        # Gain de conversion haut : actif quand le gain (effectif) atteint le
        # seuil du profil et que le driver a le contrôle.
        self.hcg: bool = False
        self.hcg_available: bool = False
        # ClearHDR : RAW 16 bits vrai (noir inchangé à 3200), plein champ seulement.
        self.hdr: bool = False
        self.hdr_available: bool = False
        self._lock = threading.Lock()
        # Appelées par picamera2 (son thread caméra) pour chaque image
        # produite — présélection du flux /ws/raw (voir add_frame_callback).
        self._frame_callbacks: list = []
        # Captures RAW seules en cours (SER, empilements) : le flux ISP "main"
        # passe à RAW_ONLY_MAIN_WIDTH px. En pleine taille il plafonne le
        # pipeline (mesuré 2026-11-26 : 4K ~30 i/s au lieu de 43,8, crop
        # 1920×1080 ~105 au lieu de 137,6) ; picamera2 ne permet pas de s'en passer.
        self._raw_only: set[str] = set()
        # Vidéo MP4 en cours : largeur maximale du flux main (0 = pleine
        # taille). L'encodage H.264 est logiciel sur Pi 5 (pas d'encodeur
        # matériel) : en 3856×2180 il ne tient que ~7,7 i/s.
        self._video_width: int = 0
        # Orientation de l'image (Transform de libcamera, faite par le
        # capteur) : bit 0 miroir gauche-droite, bit 1 miroir haut-bas,
        # 3 = 180° ; gardée par capteur. L'IMX585 garde l'ordre RGGB dans les
        # quatre cas (il décale sa lecture ; tools/flip_check_imx585.py,
        # 2026-11-26) : bayer inchangé.
        from backend.config import read_state
        state = read_state()
        self.orientation: int = int(state.get("orientations", {}).get(self.profile.name, 0)) & 3
        # Réglages ISP (flux "main" : aperçu, PNG, MP4, JPEG AllSky ; pas le
        # RAW), mêmes bornes et défauts que Multicam ; gardés d'un démarrage à l'autre
        self.isp: dict = {**ISP_DEFAULTS, **{k: v for k, v in state.get("isp", {}).items() if k in ISP_DEFAULTS}}

    # ── Propriétés attendues par le flux /ws/raw (contrat Multicam) ──────
    @property
    def sensor(self) -> str:
        return self.profile.name

    @property
    def raw_bits(self) -> int:
        return bits_from_format(self.current_raw_mode.format)

    @property
    def raw_size(self) -> tuple[int, int]:
        return self.current_raw_mode.delivered_size

    @property
    def bayer_pattern(self) -> str:
        return self.current_raw_mode.bayer

    @property
    def current_raw_mode(self) -> RawMode:
        return self._sized(self.profile.get_raw_mode(self.raw_mode))

    def _sized(self, mode: RawMode) -> RawMode:
        if mode.roi:
            mode = replace(mode, size=self.roi_size)
        # ClearHDR : vrai 16 bits (même échelle que le 12 bits justifié MSB)
        return replace(mode, format="SRGGB16") if self.hdr and not mode.sensor_crop else mode

    def open(self) -> None:
        from backend.camera.libcamera_env import use_custom_libcamera

        use_custom_libcamera()
        from picamera2 import Picamera2  # import tardif : absent/cassé hors Pi

        # Avant Picamera2() : libcamera relève les tailles du capteur (dont
        # celle du mode roi) à la création de son CameraManager.
        self._write_sensor_ctrls()
        if self.current_raw_mode.roi and not self.roi_available:
            self.reset_mode_to_default()
        picam2 = Picamera2()
        self._configure(picam2)
        picam2.post_callback = self._dispatch_frame
        # réglages AVANT le démarrage : pris dès la première image (après,
        # les premières images partaient à la pose par défaut de libcamera)
        self._picam2 = picam2
        self._apply_controls()
        self._settle()
        picam2.start()
        mode = self.current_raw_mode
        log.info("Caméra ouverte: %s / mode %s (%s)", self.profile.name, mode.name, mode.size)

    RAW_ONLY_MAIN_WIDTH = 640

    @property
    def raw_only(self) -> bool:
        return bool(self._raw_only)

    def set_raw_only(self, owner: str, on: bool) -> None:
        """`owner` (« ser », « lucky », « live », « galaxy ») n'a besoin que du
        RAW : tant qu'au moins un l'est, flux main réduit (relance du flux,
        sans réouverture, seulement quand l'état change). Jamais depuis le
        thread caméra de picamera2."""
        with self._lock:
            before = bool(self._raw_only)
            if on:
                self._raw_only.add(owner)
            else:
                self._raw_only.discard(owner)
            if bool(self._raw_only) != before and self._picam2 is not None:
                self._restart()
                log.warning("Flux main %s", "réduit (capture RAW seule)" if self._raw_only else "rétabli")

    def set_video_width(self, width: int) -> None:
        """Largeur maximale du flux main pendant une vidéo MP4 (0 = pleine
        taille) ; relance le flux seulement si la taille livrée change.
        Jamais depuis le thread caméra de picamera2."""
        with self._lock:
            before = self._main_size(self.current_raw_mode)
            self._video_width = max(0, int(width))
            if self._main_size(self.current_raw_mode) != before and self._picam2 is not None:
                self._restart()
                log.info("Flux main %s pour la vidéo", self._main_size(self.current_raw_mode))

    def _main_size(self, mode: RawMode) -> tuple[int, int]:
        w, h = mode.delivered_size
        mw = self.RAW_ONLY_MAIN_WIDTH if self._raw_only else self._video_width
        if not mw or w <= mw:
            return (w, h)
        return (mw, max(2, round(mw * h / w / 2) * 2))

    def _configure(self, picam2) -> None:
        from libcamera import Transform
        mode = self.current_raw_mode
        config = picam2.create_video_configuration(
            # unpacked=True : sur Pi 5, le pipeline PiSP/CFE livre par défaut
            # le flux "raw" en RGGB_PISP_COMP1 (companding compressé avec
            # perte), même en demandant explicitement un format *_CSI2P —
            # unpacked force un vrai flux linéaire non compressé (SRGGB16,
            # 16 bits/pixel conteneur pour une précision réelle de
            # mode.format, ex. 12 bits). Vérifié empiriquement sur IMX585 :
            # sans ce flag, stride/framesize correspondent à du compressé,
            # pas aux bits/pixel attendus.
            raw={"size": mode.size, "format": "SRGGB" + str(bits_from_format(mode.format)), "unpacked": True},
            main={"size": self._main_size(mode)},
            transform=Transform(hflip=self.orientation & 1, vflip=(self.orientation >> 1) & 1),
        )
        picam2.configure(config)
        raw = picam2.camera_configuration()["raw"]
        self._raw_stride = raw["stride"]
        told = str(raw["format"])[1:5]
        if told != mode.bayer:
            log.warning("Bayer : libcamera annonce %s, profil %s (orientation %d)",
                        told, mode.bayer, self.orientation)
        if tuple(raw["size"]) != tuple(mode.size):
            # libcamera a pris le mode capteur le plus proche : taille roi
            # pas encore relevée (CameraManager resté ouvert ?).
            log.warning("Mode %s : flux RAW %s au lieu de %s", mode.name, tuple(raw["size"]), mode.size)

    def _apply_controls(self) -> None:
        if self._picam2 is not None:
            self._picam2.set_controls({"AnalogueGain": self.analog_gain, "ExposureTime": self.exposure_us,
                                       "FrameDurationLimits": self._frame_duration(),
                                       "ColourGains": (self.wb_red, self.wb_blue),
                                       **self._isp_controls()})

    def _isp_controls(self) -> dict:
        return {_ISP_CTRL[k]: (int(v) if k == "noise_reduction" else float(v)) for k, v in self.isp.items()}

    def set_isp(self, **values) -> dict:
        """Contraste, netteté, saturation, luminosité, réduction du bruit
        (0 aucune, 1 rapide, 2 haute qualité, 3 minimale) : flux "main"
        seulement, le RAW n'en dépend pas. Valeurs absentes inchangées."""
        for k, v in values.items():
            if k in ISP_RANGES and v is not None:
                lo, hi = ISP_RANGES[k]
                v = max(lo, min(hi, v))
                self.isp[k] = int(v) if k == "noise_reduction" else round(float(v), 2)
        if self._picam2 is not None:
            self._picam2.set_controls(self._isp_controls())
        from backend.config import read_state, write_state
        state = read_state()
        state["isp"] = dict(self.isp)
        try:
            write_state(state)
        except OSError:
            log.exception("Réglages ISP non enregistrés")
        return dict(self.isp)

    def _frame_duration(self) -> tuple[int, int]:
        """Durée de trame = pose (comme Multicam) : sans cela libcamera garde
        sa durée par défaut (~30 i/s) même en pose courte ; le plancher réel
        est celui du mode capteur, imposé par le driver."""
        return (self.exposure_us, self.exposure_us)

    def set_orientation(self, orientation: int) -> None:
        """Orientation (0 normale, 1 miroir gauche-droite, 2 miroir haut-bas,
        3 = 180°), appliquée par le capteur : aperçu, photos, RAW, SER et
        empilements dans le même sens. Le décalage du crop suit l'image
        affichée (driver) : inversé sur les axes retournés pour garder la
        même zone du ciel."""
        orientation = int(orientation) & 3
        with self._lock:
            changed = self.orientation ^ orientation
            if not changed:
                return
            x, y = self.crop_offset
            self.crop_offset = (-x if changed & 1 else x, -y if changed & 2 else y)
            self.orientation = orientation
            if self._picam2 is not None:
                self._restart()
        from backend.config import read_state, write_state
        state = read_state()
        state["orientations"] = {**state.get("orientations", {}), self.profile.name: orientation}
        try:
            write_state(state)
        except OSError:
            log.exception("Orientation non enregistrée")
        log.warning("Orientation %d", orientation)

    def set_mode(self, name: str) -> None:
        """Change de mode capteur à chaud (stop → reconfigure → start), en
        gardant gain/pose/balance."""
        mode = self._sized(self.profile.get_raw_mode(name))   # ValueError si inconnu
        if mode.roi and not self.roi_available:
            raise ValueError("driver sans fenêtre libre (mode roi)")
        if mode.sensor_crop and self.hdr:
            raise ValueError("ClearHDR actif : modes plein champ seulement")
        with self._lock:
            self.raw_mode = name
            if mode.sensor_crop and self.profile.crop_ctrl_ids is not None:
                # même centre, ramené dans la matrice pour cette taille de fenêtre
                self.crop_offset = self._clamp_crop(mode, *self.crop_offset)
            self._restart()
        log.info("Mode capteur → %s", name)

    def _restart(self, reopen: bool = False) -> None:
        """Relance le flux pour que le driver reprenne ses contrôles maison.
        `reopen` ferme complètement picamera2 et son CameraManager : seul moyen
        pour que libcamera relève une nouvelle taille de fenêtre roi."""
        if self._picam2 is None:
            self._write_sensor_ctrls()
            return
        if reopen:
            picam2, self._picam2 = self._picam2, None
            picam2.stop()
            picam2.close()
            del picam2
            self.open()
            return
        self._picam2.stop()
        self._write_sensor_ctrls()
        self._configure(self._picam2)
        self._apply_controls()          # avant le démarrage (voir open)
        self._settle()
        self._picam2.start()

    def _clamp_crop(self, mode: RawMode, x: int, y: int) -> tuple[int, int]:
        sw, sh = self.profile.raw_size
        mx, my = (sw - mode.size[0]) // 2, (sh - mode.size[1]) // 2
        return (max(-mx, min(mx, int(x))), max(-my, min(my, int(y))))

    def _write_sensor_ctrls(self) -> None:
        """Contrôles maison du driver, flux arrêté : ClearHDR, HCG, position du
        crop, taille roi et lecture rapide (WDR, roi et lecture rapide sont
        verrouillés par le driver pendant le flux)."""
        p = self.profile
        if p.crop_ctrl_ids is None and p.hcg_ctrl_id is None:
            return
        dev = sensor_ctrl.find_subdev(p.name)
        if dev is None:
            log.warning("Subdev %s introuvable : contrôles du driver non appliqués", p.name)
            return
        values = []
        self.hdr_available = p.wdr_ctrl_id is not None and sensor_ctrl.has_ctrl(dev, p.wdr_ctrl_id)
        if self.hdr_available:
            values.append((p.wdr_ctrl_id, int(self.hdr)))   # avant le HCG : le WDR le coupe
        self.hcg_available = p.hcg_ctrl_id is not None and sensor_ctrl.has_ctrl(dev, p.hcg_ctrl_id)
        if self.hcg_available:
            self.hcg = self._want_hcg(self.gain)
            values.append((p.hcg_ctrl_id, int(self.hcg)))
        if p.crop_ctrl_ids is None:
            for cid, v in values:
                sensor_ctrl.set_ctrl(dev, cid, v)
            return
        values += list(zip(p.crop_ctrl_ids, self.crop_offset))
        self.roi_available = p.roi_ctrl_ids is not None and sensor_ctrl.has_ctrl(dev, p.roi_ctrl_ids[0])
        if self.roi_available:
            values += list(zip(p.roi_ctrl_ids, self.roi_size))
        if p.crop_fast_ctrl_id is not None and sensor_ctrl.has_ctrl(dev, p.crop_fast_ctrl_id):
            values.append((p.crop_fast_ctrl_id, int(self.crop_fast)))
        for cid, v in values:
            sensor_ctrl.set_ctrl(dev, cid, v)

    def _align_roi(self, width: int, height: int) -> tuple[int, int]:
        """Taille roi au pas du driver, entre le minimum et la matrice."""
        p = self.profile
        out = []
        for v, lo, step, hi in zip((width, height), p.roi_min, p.roi_step, p.raw_size):
            v = lo + int((max(lo, min(hi, int(v))) - lo) / step + 0.5) * step  # comme Math.round (UI)
            out.append(min(v, hi - (hi - lo) % step))
        return out[0], out[1]

    def set_roi(self, x: int, y: int, width: int, height: int) -> None:
        """Fenêtre crop de taille libre (alignée au pas du driver) centrée à
        (x, y) depuis le centre de la matrice. La caméra est rouverte en
        entier (~1-2 s) pour que libcamera voie la nouvelle taille."""
        mode = next((m for m in self.profile.raw_modes if m.roi), None)
        if mode is None or not self.roi_available:
            raise ValueError(f"{self.profile.name} : pas de fenêtre libre (driver trop ancien ?)")
        if self.hdr:
            raise ValueError("ClearHDR actif : modes plein champ seulement")
        with self._lock:
            size = self._align_roi(width, height)
            reopen = size != self.roi_size
            self.roi_size = size
            self.raw_mode = mode.name
            self.crop_offset = self._clamp_crop(self.current_raw_mode, x, y)
            self._restart(reopen=reopen)
        log.info("Fenêtre libre %s, décalage %s", self.roi_size, self.crop_offset)

    def set_crop_fast(self, enabled: bool) -> None:
        """Lecture rapide des crops (durée de ligne réduite avec la largeur),
        expérimentale : prise en compte au prochain réglage de format."""
        if self.profile.crop_fast_ctrl_id is None or not self.roi_available:
            raise ValueError(f"{self.profile.name} : lecture rapide non disponible")
        with self._lock:
            self.crop_fast = bool(enabled)
            self._restart()
        log.info("Lecture rapide des crops : %s", self.crop_fast)

    def frame_rate_max(self, mode: RawMode) -> float | None:
        """Cadence maximale estimée du mode (pose plus courte que la trame)."""
        t = self.profile.crop_timing
        return None if t is None else t.fps(mode.size, mode.sensor_crop, self.crop_fast)

    def set_crop(self, x: int, y: int, mode_name: str | None = None) -> None:
        """Place la fenêtre crop (décalage depuis le centre, px natifs) et
        passe au besoin dans le mode crop `mode_name`. Le flux est relancé
        pour que le driver la reprenne au démarrage, comme pour set_mode."""
        if self.profile.crop_ctrl_ids is None:
            raise ValueError(f"{self.profile.name} : pas de crop déplaçable")
        mode = self._sized(self.profile.get_raw_mode(mode_name or self.raw_mode))
        if not mode.sensor_crop:
            raise ValueError(f"{mode.name} n'est pas un mode crop")
        if mode.roi and not self.roi_available:
            raise ValueError("driver sans fenêtre libre (mode roi)")
        if self.hdr:
            raise ValueError("ClearHDR actif : modes plein champ seulement")
        with self._lock:
            self.crop_offset = self._clamp_crop(mode, x, y)
            self.raw_mode = mode.name
            self._restart()
        log.info("Crop %s, décalage %s", mode.name, self.crop_offset)

    def crop_move_available(self) -> str | None:
        """None si la fenêtre peut bouger en plein flux, sinon la raison."""
        if self.profile.crop_ctrl_ids is None:
            return f"{self.profile.name} : pas de crop déplaçable"
        if not self.current_raw_mode.sensor_crop:
            return "mode capteur plein champ (choisir un crop ou la zone libre)"
        return None

    def move_crop_live(self, dx: int, dy: int) -> tuple[int, int]:
        """Décale la fenêtre crop de (dx, dy) px natifs SANS relancer le flux :
        le driver réécrit PIX_HST/PIX_VST, pris en compte dès la trame
        suivante (mesuré 2026-12-08, tools/test_imx585_crop_move.py). Borné
        à la matrice ; renvoie le décalage effectivement appliqué."""
        reason = self.crop_move_available()
        if reason:
            raise ValueError(reason)
        dev = sensor_ctrl.find_subdev(self.profile.name)
        if dev is None:
            raise RuntimeError(f"subdev {self.profile.name} introuvable")
        with self._lock:
            old = self.crop_offset
            new = self._clamp_crop(self.current_raw_mode, old[0] + int(dx), old[1] + int(dy))
            if new == old:
                return (0, 0)
            cx, cy = self.profile.crop_ctrl_ids
            if new[0] != old[0]:
                sensor_ctrl.set_ctrl(dev, cx, new[0])
            if new[1] != old[1]:
                sensor_ctrl.set_ctrl(dev, cy, new[1])
            self.crop_offset = new
        return (new[0] - old[0], new[1] - old[1])

    def set_wb(self, red: float, blue: float) -> None:
        """Gains couleur de l'ISP (flux "main" seulement, le RAW n'en dépend pas)."""
        self.wb_red = max(0.1, min(8.0, red))
        self.wb_blue = max(0.1, min(8.0, blue))
        if self._picam2 is not None:
            self._picam2.set_controls({"ColourGains": (self.wb_red, self.wb_blue)})

    def _dispatch_frame(self, request) -> None:
        for fn in list(self._frame_callbacks):
            try:
                fn(request)
            except Exception:
                log.exception("Callback d'image en échec")

    def add_frame_callback(self, fn) -> None:
        """`fn(request)` est appelée dans le thread caméra pour chaque image
        produite, y compris celles qu'aucune capture ne demande. Elle doit
        rendre la main vite (request.acquire() pour garder l'image)."""
        self._frame_callbacks.append(fn)

    def remove_frame_callback(self, fn) -> None:
        if fn in self._frame_callbacks:
            self._frame_callbacks.remove(fn)

    def reset_mode_to_default(self) -> None:
        self.raw_mode = self.profile.raw_modes[0].name

    @property
    def gain_max(self) -> float:
        """Gain effectif maximal (analogique max × facteur HCG si disponible)."""
        if self.hdr:
            return self.profile.hdr_gain_max
        return self.profile.gain_max * (self.profile.hcg_factor if self.hcg_available else 1.0)

    @property
    def analog_gain(self) -> float:
        """Gain analogique demandé à libcamera pour le gain effectif courant."""
        return self.gain / self.profile.hcg_factor if self.hcg else self.gain

    def _want_hcg(self, gain: float) -> bool:
        t = self.profile.hcg_threshold
        return self.hcg_available and not self.hdr and t is not None and gain >= t

    def set_gain(self, gain: float) -> None:
        """Gain effectif (équivalent LCG). Au passage du seuil, le HCG est
        basculé à chaud : le driver l'écrit tout de suite, libcamera applique
        le nouveau gain analogique une ou deux images plus tard (transition)."""
        self.gain = max(1.0, min(self.gain_max, float(gain)))
        hcg = self._want_hcg(self.gain)
        if hcg != self.hcg:
            self.hcg = hcg
            dev = sensor_ctrl.find_subdev(self.profile.name)
            if dev is not None:
                sensor_ctrl.set_ctrl(dev, self.profile.hcg_ctrl_id, int(hcg))
            log.info("HCG %s (gain effectif %.1f)", "activé" if hcg else "désactivé", self.gain)
        self._write_controls({"AnalogueGain": self.analog_gain}, self.exposure_us)

    # Pose à partir de laquelle un changement de pose ou de gain relance le
    # flux : picamera2 joint les réglages aux requêtes suivantes, et ~6
    # requêtes sont déjà en file (6 × la pose en cours). Mesuré 2026-11-26 :
    # pose 10 s → 100 ms, rien d'appliqué au bout de 40 s à chaud ; 1,2 s en
    # relançant le flux. stop() n'annule pas une capture en attente dans un
    # autre thread (Live, AllSky) : elle reçoit la première image du flux relancé.
    LONG_EXPOSURE_RESTART_US = 500_000

    def _write_controls(self, ctrls: dict, current_exposure_us: int) -> None:
        if self._picam2 is None:
            return
        if current_exposure_us < self.LONG_EXPOSURE_RESTART_US:
            self._picam2.set_controls(ctrls)
            return
        with self._lock:
            picam2 = self._picam2
            if picam2 is None:
                return
            # Une capture en attente (Live, AllSky…) ferait attendre stop()
            # jusqu'à la fin de la pose en cours : on l'annule ; elle reprend
            # une fois le flux relancé (_capture_settled).
            picam2.cancel_all_and_flush()
            picam2.stop()
            self._apply_controls()      # tous les réglages, pris dès la première requête
            self._settle(current_exposure_us)
            picam2.start()
        log.info("Pose en cours %.1f s : flux relancé pour appliquer %s", current_exposure_us / 1e6, sorted(ctrls))

    # Après un démarrage du flux ou un changement de pose, picamera2 peut
    # rendre des images à une autre pose que la demande : première image du
    # flux (écourtée par le capteur, ou à la pose par défaut de libcamera :
    # 21-33 ms mesurés le 2026-11-26) ou requêtes déjà en file. Les captures
    # RAW écartent ces images si elles tombent dans la fenêtre qui suit le
    # changement (horodatage capteur, CLOCK_MONOTONIC), au plus
    # SETTLE_MAX_SKIP fois : une pose bornée par le capteur finit par passer.
    SETTLE_MAX_SKIP = 8

    def _settle(self, previous_exposure_us: int = 0) -> None:
        """Repère posé juste AVANT le démarrage du flux ou l'envoi de la pose."""
        longest_ns = max(self.exposure_us, previous_exposure_us) * 1000
        self._settle_ns = time.monotonic_ns()
        self._settle_end_ns = self._settle_ns + 2 * longest_ns + 1_000_000_000

    def _wrong_exposure(self, md: dict) -> bool:
        got = int(md.get("ExposureTime", 0))
        if abs(got - self.exposure_us) <= max(0.1 * self.exposure_us, 2000):
            return False
        return int(md.get("SensorTimestamp", 0)) < getattr(self, "_settle_end_ns", 0)

    def _capture_settled(self):
        """capture_request() qui écarte les images à une autre pose que celle
        demandée juste après un démarrage ou un changement (au plus
        SETTLE_MAX_SKIP) ; l'appelant libère la requête rendue."""
        from concurrent.futures import CancelledError
        skipped = 0
        while True:
            try:
                request = self._picam2.capture_request()
            except CancelledError:
                with self._lock:        # relance du flux en cours : attendre sa fin
                    pass
                if self._picam2 is None:
                    raise RuntimeError("caméra fermée")
                continue
            if skipped >= self.SETTLE_MAX_SKIP or not self._wrong_exposure(request.get_metadata()):
                return request
            request.release()
            skipped += 1

    def _frame_gain(self, md: dict) -> float:
        """Gain effectif d'une image d'après ses métadonnées libcamera."""
        g = float(md.get("AnalogueGain", 0.0))
        return g * self.profile.hcg_factor if self.hcg else g

    def _e_per_unit(self, mode: RawMode, gain: float) -> float | None:
        """e- par ADU (vraies valeurs aux bits du capteur, unité des FITS) :
        ∝ 1/gain effectif ; binning 2×2 = moyenne de 4 px (×4)."""
        k = self.profile.e_per_adu
        if k is None or gain <= 0:
            return None
        if self.hdr:   # ADU16 du ClearHDR : 16× l'échelle 12 bits, × pente HDR
            k /= 16 * self.profile.hdr_adu_ratio
        return k / gain * (4 if mode.binned else 1)

    def set_hdr(self, enabled: bool) -> None:
        """ClearHDR (plein champ) : WIDE_DYNAMIC_RANGE change les formats du
        capteur, la caméra est rouverte en entier comme pour la fenêtre roi."""
        if not self.hdr_available:
            raise ValueError(f"{self.profile.name} : ClearHDR non disponible")
        if enabled and self.current_raw_mode.sensor_crop:
            raise ValueError("ClearHDR : modes plein champ seulement (pas de crop)")
        with self._lock:
            self.hdr = bool(enabled)
            self.gain = max(1.0, min(self.gain_max, self.gain))
            self.hcg = self._want_hcg(self.gain)
            self._restart(reopen=True)
        log.info("ClearHDR : %s", self.hdr)

    def set_exposure_us(self, exposure_us: int) -> None:
        current = self.exposure_us
        self.exposure_us = max(1, int(exposure_us))
        if self.exposure_us == current:
            return
        self._settle(current)
        self._write_controls({"ExposureTime": self.exposure_us,
                              "FrameDurationLimits": self._frame_duration()}, current)

    def capture_raw_packed(self) -> tuple[bytes, FrameMeta]:
        """Capture une frame RAW empaquetée, sans dépaquetage ni traitement
        — contrat /guide/frame : le Pi ne fait jamais de travail CPU
        optionnel pendant le guidage (dépaquetage fait côté M8S)."""
        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        mode = self.current_raw_mode
        request = self._capture_settled()
        try:
            buf = request.make_buffer("raw")
            md = request.get_metadata()
        finally:
            request.release()
        meta = FrameMeta(
            width=mode.delivered_size[0],
            height=mode.delivered_size[1],
            stride=self._raw_stride,
            bits=bits_from_format(mode.format),
            bayer=mode.bayer,
            raw_mode=mode.name,
            binned=mode.binned,
            sensor=self.profile.name,
            exposure_us=int(md.get("ExposureTime", 0)),
            gain=self._frame_gain(md),
            sensor_timestamp_ns=int(md.get("SensorTimestamp", 0)),
            wall_time=time.time(),
            hcg=self.hcg,
            e_per_unit=self._e_per_unit(mode, self._frame_gain(md)),
        )
        return bytes(buf), meta

    def capture_raw_array(self):
        """Frame RAW en array numpy uint16 (height, width), valeurs linéaires
        sur `mode.format` bits. Simple par rapport à l'équivalent Multicam
        (_unpack_raw12/_unpack_raw10 en bit-packing manuel) parce que notre
        flux raw est déjà configuré `unpacked=True` (voir open()) — chaque
        pixel est déjà un uint16 entier, il n'y a que le padding de stride à
        retirer, pas de bits à extraire d'un empaquetage 12/10 bits sur 3/5
        octets."""
        import numpy as np

        payload, meta = self.capture_raw_packed()
        row_words = meta.stride // 2
        array = np.frombuffer(payload, dtype="<u2").reshape(-1, row_words)
        return array[: meta.height, : meta.width], meta

    def capture_raw_u16(self):
        """(RAW uint16 justifié MSB (h, w), métadonnées libcamera) — le flux
        est déjà dépaqueté par le PiSP (unpacked=True) : contrairement à
        Multicam sur Pi Zero, aucun dépaquetage logiciel."""
        import numpy as np

        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        mode = self.current_raw_mode
        request = self._capture_settled()
        try:
            buf = request.make_buffer("raw")
            md = request.get_metadata()
        finally:
            request.release()
        rows = np.frombuffer(buf, dtype="<u2").reshape(-1, self._raw_stride // 2)
        w, h = mode.delivered_size
        return rows[:h, :w], md

    def capture_frame(self):
        """Image ISP "main" en BGR uint8 (h, w, 3)."""
        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        array = self._picam2.capture_array("main")
        # XBGR8888 = octets [R, G, B, X] en mémoire (mesuré : gain rouge de
        # l'ISP → canal 0) ; inversé pour obtenir du BGR (OpenCV).
        return array[:, :, :3][:, :, ::-1].copy()

    def status(self) -> dict:
        """Statut au format de Multicam (pages Live/Lucky Stack)."""
        modes = [self._sized(m) for m in self.profile.raw_modes if not m.roi or self.roi_available]
        return {
            "sensor": self.sensor, "gain": self.gain, "gain_max": self.gain_max,
            "hcg": self.hcg, "hcg_threshold": self.profile.hcg_threshold if self.hcg_available else None,
            "hcg_factor": self.profile.hcg_factor, "analog_gain": round(self.analog_gain, 3),
            "hdr": self.hdr, "hdr_available": self.hdr_available,
            "exposure_us": self.exposure_us, "exposure_ms": self.exposure_us / 1000,
            "raw_mode": self.raw_mode, "raw_modes": [m.name for m in modes],
            "raw_modes_info": [
                {"name": m.name, "width": m.delivered_size[0], "height": m.delivered_size[1],
                 "binned": m.binned, "bits": bits_from_format(m.format), "sensor_crop": m.sensor_crop,
                 "roi": m.roi, "fps_max": self.frame_rate_max(m)}
                for m in modes],
            "roi_available": self.roi_available, "roi_min": list(self.profile.roi_min),
            "roi_step": list(self.profile.roi_step), "crop_fast": self.crop_fast,
            "crop_timing": vars(self.profile.crop_timing) if self.profile.crop_timing else None,
            "raw_size": list(self.raw_size), "wb_red": self.wb_red, "wb_blue": self.wb_blue,
            "sensor_size": list(self.profile.raw_size), "crop_offset": list(self.crop_offset),
            "crop_movable": self.profile.crop_ctrl_ids is not None,
            "open": self._picam2 is not None,
            "raw_only": sorted(self._raw_only),
            "orientation": self.orientation,
            "isp": dict(self.isp),
        }

    def capture_preview_jpeg(self, quality: int = 80) -> bytes:
        """Snapshot JPEG du flux ISP "main" — utilisé par la preview live
        de l'UI, jamais par le chemin /guide/frame (raw, non traité).
        Encodage OpenCV : 18 ms contre 75 ms pour PIL en 1928×1090 (mesuré),
        soit ~20 % d'un cœur au lieu de ~75 % à 10 i/s."""
        import cv2

        if self._picam2 is None:
            raise RuntimeError("caméra non ouverte")
        array = self._picam2.capture_array("main")
        # XBGR8888 = [R, G, B, X] en mémoire (mesuré) → BGR pour OpenCV.
        bgr = cv2.cvtColor(array, cv2.COLOR_RGBA2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
        if not ok:
            raise RuntimeError("encodage JPEG de la preview en échec")
        return buf.tobytes()

    def close(self) -> None:
        if self._picam2 is not None:
            self._picam2.close()
            self._picam2 = None

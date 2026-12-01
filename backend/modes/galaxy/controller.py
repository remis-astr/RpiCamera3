"""Contrôleur Galaxy — filtre de structure galactique (GalaxyEnhancer) appliqué
en post-traitement d'une image ciel profond, réglable à chaud depuis l'UI.

Comme dans Rpicamera2, le filtre agit APRÈS l'étirement (image 8-bit) : il
renforce bras spiraux / halos / poussières sur un stack déjà visible. Trois
sources :
  - **camera** : empilement propre à Galaxy (GalaxyStack : moteur, réglages,
    étirement et fusion à lui), indépendant de l'onglet Live Stack.
  - **live** : le stack en cours du mode Live Stack (relu à chaque nouvelle
    frame empilée) — on ne duplique pas le pipeline d'empilement.
  - **fichier** : une image de la galerie (PNG/JPG 8 ou 16 bits, FITS mono
    ou RGB) — les sources non 8-bit sont étirées comme l'affichage Live.

Toute la chaîne est en float32 [0, 1] (image de base, filtre, résultat) : en
8 bits, le gamma boost du filtre étirait les halos faibles d'un stack lisse
en paliers (49 % de voisins égaux contre 0,2 %), et le FITS sauvé n'avait que
256 niveaux. Seuls l'aperçu JPEG et le PNG sont en 8 bits.

Couleur (fond neutre, balance, vert, gradient : backend/processing/dso_color.py)
avant le filtre, comme l'étirement : réglages de l'onglet Live Stack en suivi
du Live, réglages propres à Galaxy (self.stack.color) pour l'empilement
caméra et les FITS chargés (linéaires). PNG/JPG : déjà étirés, inchangés.

Sur la caméra ou en suivi du Live, une fusion HDR pondérée (backend/processing/hdr_fusion.py)
est appliquée à chaque image RAW AVANT l'empilement, comme dans Rpicamera2 où
elle faisait ressortir très vite les galaxies : Galaxy la pose sur son propre
empilement, ou sur le Live Stack (set_frame_fusion) tant qu'il le suit ; elle
est retirée du Live dès que Galaxy ne le suit plus.

Le filtre coûte ~1 s en 1080p (bien plus en 4K) : il tourne dans un thread
qui ne retraite que si la source ou les paramètres ont changé. Un réglage
pendant un traitement relance simplement un passage ensuite.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from backend.modes.galaxy.filter import GALAXY_PRESETS, GalaxyEnhancer
from backend.modes.live_stack.controller import LiveStackController
from backend.processing.stretch import StretchParams, stretch_f32, to_u8

log = logging.getLogger(__name__)

# Paramètres réglables depuis l'UI (sous-ensemble des attributs du filtre)
PARAM_KEYS = ("galaxy_type", "star_reduction", "star_kernel", "sigma_min",
              "sigma_max", "enhancement", "usm_strength", "n_scales")


def load_fits_rgb(path: Path) -> np.ndarray:
    """FITS mono ou RGB → RGB float32 (H, W, 3) linéaire."""
    from astropy.io import fits as _fits
    with _fits.open(path) as hdul:
        data = np.asarray(hdul[0].data, dtype=np.float32)
    if data.ndim == 3 and data.shape[0] == 3:   # FITS RGB : (3, H, W)
        data = np.transpose(data, (1, 2, 0))
    if data.ndim == 2:
        data = np.repeat(data[:, :, None], 3, axis=2)
    return np.ascontiguousarray(data)


def load_image_bgr(path: Path) -> np.ndarray:
    """Charge une image PNG/JPG/TIFF de la galerie en BGR float32 [0, 1]
    (étirée si > 8 bits). Les FITS passent par load_fits_rgb (couleur de
    Galaxy)."""
    img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError(f"image illisible: {path.name}")
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    if img.dtype != np.uint8:   # PNG 16 bits : étirement comme l'affichage
        rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB).astype(np.float32)
        return cv2.cvtColor(stretch_f32(rgb, StretchParams()), cv2.COLOR_RGB2BGR)
    return img.astype(np.float32) * np.float32(1.0 / 255.0)


def _jpeg(bgr: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", to_u8(bgr) if bgr.dtype != np.uint8 else bgr,
                           [cv2.IMWRITE_JPEG_QUALITY, 88])
    return buf.tobytes() if ok else b""


class GalaxyStack(LiveStackController):
    """Empilement caméra propre à Galaxy : même moteur que Live Stack, mais
    instance séparée. Galaxy affiche l'image filtrée : pas d'aperçu JPEG ici."""

    def _render(self, rgb):
        return None


class GalaxyController:
    def __init__(self, storage, livestack_getter=None):
        self.storage = storage
        # Fonction renvoyant le LiveStackController (ou None) — résolue à
        # l'usage, le Live Stack étant créé paresseusement par ses routes.
        self._livestack_getter = livestack_getter
        self.stack = GalaxyStack(storage)
        self.enhancer = GalaxyEnhancer()
        self.enhancer.enabled = True
        self.preset = 1
        self.enhancer.apply_preset(self.preset)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.source: str | None = None        # 'camera' | 'live' | 'file' | None
        self.source_name: str | None = None
        self._base: np.ndarray | None = None  # BGR uint8 avant filtre
        self._live_seen = -1                  # nb empilées déjà traité (live)
        self._live_stretch: tuple | None = None  # étirement + couleur Live déjà traités
        self._file_rgb: np.ndarray | None = None  # FITS chargé (linéaire)
        self._file_key: tuple | None = None       # couleur déjà appliquée au FITS
        self._dirty = False
        self.result: np.ndarray | None = None
        self.before_jpeg: bytes | None = None
        self.after_jpeg: bytes | None = None
        self.busy = False
        self.passes = 0
        self.elapsed_ms = 0
        self.error: str | None = None
        # Fusion HDR par image avant empilement (Live) : 1 niveau = coupée.
        # Défaut de Rpicamera2 : 2 bits écrêtés, soit 3 niveaux à poids égaux.
        self.fusion_levels = 3
        self.fusion_weights = [100] * 8

    # ── Paramètres ───────────────────────────────────────────────────────
    def apply_preset(self, idx: int) -> None:
        with self._lock:
            self.preset = idx
            self.enhancer.apply_preset(idx)
            self._dirty = True
        self._wake.set()

    def configure(self, **kwargs) -> None:
        vals = {k: v for k, v in kwargs.items() if k in PARAM_KEYS and v is not None}
        if not vals:
            return
        with self._lock:
            self.enhancer.configure(**vals)
            self._dirty = True
        self._wake.set()

    def set_fusion(self, levels: int | None = None, weights=None) -> None:
        if levels is not None:
            self.fusion_levels = max(1, min(8, int(levels)))
        if weights is not None:
            w = [max(0, min(100, int(v))) for v in weights][:8]
            self.fusion_weights = w + [100] * (8 - len(w))
        self._push_fusion()

    def _push_fusion(self) -> None:
        """Fusion sur l'empilement propre ; posée (suivi) ou retirée sur le Live Stack."""
        self.stack.set_frame_fusion(self.fusion_levels, self.fusion_weights[:self.fusion_levels])
        ls = self._livestack_getter() if self._livestack_getter else None
        if ls is None:
            return
        if self.source == "live":
            ls.set_frame_fusion(self.fusion_levels, self.fusion_weights[:self.fusion_levels])
        else:
            ls.set_frame_fusion(None)

    def params(self) -> dict:
        e = self.enhancer
        return {k: getattr(e, k) for k in PARAM_KEYS}

    # ── Empilement caméra propre à Galaxy ────────────────────────────────
    @property
    def mode(self) -> str | None:
        """'live' tant que l'empilement propre occupe la caméra (comme les autres modes)."""
        return self.stack.mode

    def start_camera(self, camera, config, engine: str = "rpicamera3") -> None:
        """engine : "rpicamera3" (rapide) ou "multicam" (pipeline ciel
        profond Multicam sous Node : pixels chauds, verts égalisés, tri et
        pondération sur les étoiles, drizzle Bayer — voir dso_node.py)."""
        if self.stack.mode:
            raise RuntimeError("empilement Galaxy déjà actif")
        self.stack.config = config
        self.stack.use_engine(engine)
        with self._lock:
            self.source, self.source_name = "camera", "Caméra"
            self._base = self.result = None
            self._file_rgb = None
            self.passes = 0
            self.before_jpeg = self.after_jpeg = None
            self._dirty = False
            self._live_seen = -1
            self._live_stretch = None
        self._push_fusion()   # posée ici, retirée du Live s'il était suivi
        self.stack.start_live(camera)
        self._ensure_thread()
        self._wake.set()

    def stop_camera(self) -> None:
        """Arrête l'empilement ; la dernière image reste réglable et sauvable."""
        self.stack.stop()

    def set_stretch(self, **kwargs) -> dict:
        self.stack.stretch.update(**kwargs)
        self._wake.set()
        return self.stack.stretch.as_dict()

    def set_color(self, **kwargs) -> dict:
        """Couleur de l'empilement caméra et des FITS chargés (le suivi du
        Live prend celle de l'onglet Live Stack)."""
        self.stack.color.update(**kwargs)
        self._wake.set()
        return self.stack.color.as_dict()

    def release(self) -> None:
        self.stack.release()

    # ── Sources ──────────────────────────────────────────────────────────
    def use_file(self, path: Path) -> None:
        if path.suffix.lower() in (".fits", ".fit"):
            rgb = load_fits_rgb(path)
            img = None
        else:
            rgb, img = None, load_image_bgr(path)
        with self._lock:
            self.source, self.source_name = "file", path.name
            self._file_rgb = rgb
            self._file_key = None
            self._base = img
            self.before_jpeg = None if img is None else _jpeg(img)
            self._dirty = img is not None
        self._push_fusion()
        self._ensure_thread()
        self._wake.set()

    def use_live(self) -> None:
        with self._lock:
            self.source, self.source_name = "live", "Live Stack"
            self._base = None
            self._file_rgb = None
            self._live_seen = -1
            self._live_stretch = None
        self._push_fusion()
        self._ensure_thread()
        self._wake.set()

    def stop(self) -> None:
        """Arrête le suivi du Live Stack (l'image affichée reste)."""
        with self._lock:
            if self.source == "live":
                self.source = None
        self._push_fusion()

    def shutdown(self) -> None:
        self.stop_camera()
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)

    # ── Thread de traitement ─────────────────────────────────────────────
    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="galaxy")
            self._thread.start()

    def _poll_live(self) -> None:
        """Relit le stack suivi (propre ou Live) s'il a progressé (ou si son
        étirement a changé) depuis le dernier passage."""
        source = self.source
        if source == "camera":
            ls = self.stack
        else:
            ls = self._livestack_getter() if self._livestack_getter else None
            if ls is None:
                return
            self._push_fusion()   # le Live Stack a pu être créé après use_live()
        n = ls.progress.get("stacked", 0)
        rgb = ls.last_rgb
        stretch = tuple(ls.stretch.as_dict().values()) + ls.color.key()
        if rgb is None or (n == self._live_seen and stretch == self._live_stretch):
            return
        # Même étirement et même couleur que l'aperçu du stack suivi : on
        # filtre ce que l'utilisateur a réglé et voit là-bas.
        img = cv2.cvtColor(ls._display_f32(rgb), cv2.COLOR_RGB2BGR)
        with self._lock:
            if self.source != source:
                return
            self._live_seen = n
            self._live_stretch = stretch
            self._base = img
            self.before_jpeg = _jpeg(img)
            self._dirty = True

    def _poll_file(self) -> None:
        """FITS chargé : (re)fait l'image de base si la couleur a changé."""
        rgb, color = self._file_rgb, self.stack.color
        if rgb is None or color.key() == self._file_key:
            return
        key = color.key()
        img = cv2.cvtColor(color.finish(stretch_f32(color.linear(rgb), StretchParams())),
                           cv2.COLOR_RGB2BGR)
        with self._lock:
            if self.source != "file" or self._file_rgb is not rgb:
                return
            self._file_key = key
            self._base = img
            self.before_jpeg = _jpeg(img)
            self._dirty = True

    def _loop(self) -> None:
        while not self._stop.is_set():
            # En live, on revient régulièrement voir si le stack a avancé
            self._wake.wait(timeout=1.0)
            self._wake.clear()
            if self.source in ("camera", "live"):
                try:
                    self._poll_live()
                except Exception:
                    log.exception("Lecture du stack impossible")
            elif self.source == "file":
                try:
                    self._poll_file()
                except Exception:
                    log.exception("Couleur du FITS impossible")
            with self._lock:
                if not self._dirty or self._base is None:
                    continue
                base = self._base
                self._dirty = False
                # Copie des réglages : un changement pendant le traitement
                # remet _dirty et provoque un nouveau passage.
                enh = GalaxyEnhancer()
                enh.configure(enabled=True, **self.params())
            self.busy = True
            t0 = time.perf_counter()
            try:
                out = enh.process(base)
                self.error = None
            except Exception as exc:
                log.exception("Filtre Galaxy en échec")
                self.error = str(exc)
                self.busy = False
                continue
            jpeg = _jpeg(out)
            with self._lock:
                if self._base is None:   # source relancée pendant le filtrage
                    self.busy = False
                    continue
                self.result = out
                self.after_jpeg = jpeg
                self.passes += 1
                self.elapsed_ms = int((time.perf_counter() - t0) * 1000)
            self.busy = False

    # ── Sortie ───────────────────────────────────────────────────────────
    def save(self, formats=("png",)) -> dict:
        """Image filtrée : PNG 8 bits et/ou FITS RGB float32 (valeurs 0-1 de
        l'image filtrée en float — le filtre travaille après étirement)."""
        with self._lock:
            out_img = self.result
        if out_img is None:
            raise RuntimeError("aucune image filtrée à sauver")
        base = self.storage.stack_path("galaxy", "png")
        out = {}
        if "png" in formats:
            cv2.imwrite(str(base), to_u8(out_img) if out_img.dtype != np.uint8 else out_img)
            out["png"] = str(base.relative_to(self.storage.base))
        if "fits" in formats:
            from backend.capture.fits_writer import write_stack_fits
            fits_path = base.with_suffix(".fits")
            rgb = cv2.cvtColor(out_img, cv2.COLOR_BGR2RGB).astype(np.float32)
            full = 255.0 if out_img.dtype == np.uint8 else 1.0
            from backend.astrometry.fits_wcs import solve_cards
            write_stack_fits(fits_path, rgb, full_scale=full, cards=solve_cards(rgb), stackmod="galaxy")
            out["fits"] = str(fits_path.relative_to(self.storage.base))
        return out

    def status(self) -> dict:
        base = self._base
        return {"source": self.source, "source_name": self.source_name,
                "busy": self.busy, "pending": self._dirty, "passes": self.passes,
                "elapsed_ms": self.elapsed_ms, "error": self.error,
                "size": None if base is None else [base.shape[1], base.shape[0]],
                "live_stacked": self._live_seen if self.source == "live" else None,
                "stack": {"mode": self.stack.mode, "progress": dict(self.stack.progress),
                          "engine": self.stack.engine_name,
                          "report": getattr(self.stack.engine, "last_report", None)},
                "stretch": self.stack.stretch.as_dict(),
                "color": self.stack.color.as_dict(),
                "preset": self.preset, "params": self.params(),
                "fusion_levels": self.fusion_levels,
                "fusion_weights": self.fusion_weights[:self.fusion_levels],
                "presets": [p["name"] for p in GALAXY_PRESETS]}

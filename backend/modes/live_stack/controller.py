"""Contrôleur Live Stack — relie le moteur ciel profond à la caméra/fichiers
et à l'UI. Même patron que Lucky Stack (controller.py), mais empilement
incrémental continu : chaque frame alignée sur les étoiles s'ajoute au stack.

Sources :
  - **live** : capture caméra → debayer → align → stack incrémental.
  - **rejeu** : séquence de frames (SER Bayer, ou dossier de FITS mono/RGB)
    → même pipeline. Le ciel profond se capture d'ordinaire en poses longues
    (FITS/DNG), d'où le support d'un dossier de FITS en plus du SER.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from backend.capture.ser import SerReader
from backend.modes.live_stack.config import AlignmentMode, LiveStackConfig
from backend.modes.live_stack.engine import LiveStackEngine
from backend.processing.dso_color import DsoColor
from backend.processing.stretch import StretchParams, to_u8

log = logging.getLogger(__name__)


POSE_EXTS = {".fits", ".fit", ".dng"}


def _natural_key(p: Path):
    """Tri « naturel » : img_2 avant img_10 (une séquence numérotée sans
    zéros en tête sortait sinon dans le désordre)."""
    import re
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def pose_files(folder: Path) -> list[Path]:
    """Poses d'un dossier : FITS ou DNG, triées dans l'ordre naturel. Si le
    dossier mélange les deux, le format majoritaire l'emporte."""
    files = [f for f in folder.iterdir() if f.suffix.lower() in POSE_EXTS]
    dng = [f for f in files if f.suffix.lower() == ".dng"]
    fits_ = [f for f in files if f.suffix.lower() != ".dng"]
    return sorted(dng if len(dng) > len(fits_) else fits_, key=_natural_key)


def dng_info(f: Path) -> tuple[str, int, float]:
    """(motif Bayer, décalage vers 16 bits, niveau de noir natif) d'un DNG."""
    import rawpy
    with rawpy.imread(str(f)) as r:
        desc = r.color_desc.decode()
        pattern = "".join(desc[i] for i in r.raw_pattern.flatten())
        bits = max(8, int(r.white_level).bit_length())
        return pattern, max(0, 16 - bits), float(np.mean(r.black_level_per_channel))


def read_pose(f: Path) -> np.ndarray:
    """Une pose : FITS tel quel ; DNG ramené en uint16 justifié MSB (format
    du capteur en direct), quelle que soit sa profondeur d'origine."""
    if f.suffix.lower() == ".dng":
        import rawpy
        _, shift, _ = dng_info(f)
        with rawpy.imread(str(f)) as r:
            raw = r.raw_image_visible.astype(np.uint16)
        return (raw << shift) if shift else raw
    from astropy.io import fits as _fits
    with _fits.open(f) as hdul:
        return np.asarray(hdul[0].data)


def _replay_bayer_info(path: Path) -> tuple[str, float, int]:
    """(motif Bayer, niveau de noir 16 bits, décalage vers 16 bits) d'une
    source de rejeu pour le moteur Multicam, qui attend du RAW justifié MSB.
    SER : vraies valeurs à la profondeur de l'en-tête ; dossier FITS : en-têtes
    de notre fits_writer (BAYERPAT, BITDEPTH, BLKLEVEL)."""
    from backend.capture.video import _BAYER_TO_COLOR_ID
    color_to_bayer = {v: k for k, v in _BAYER_TO_COLOR_ID.items()}
    if path.suffix.lower() == ".ser":
        with SerReader(path) as r:
            h = r.header
            return color_to_bayer.get(h.color_id, "RGGB"), 0.0, max(0, 16 - h.bit_depth)
    files = pose_files(path)
    if not files:
        return "RGGB", 0.0, 0
    # Première pose LISIBLE (une pose défectueuse en tête ne bloque pas le rejeu)
    from astropy.io import fits as _fits
    for first in files[:20]:
        try:
            if first.suffix.lower() == ".dng":
                # read_pose() livre déjà du 16 bits justifié MSB : pas de décalage
                pattern, shift, black = dng_info(first)
                return pattern, black * (1 << shift), 0
            hdr = _fits.getheader(first)
            break
        except Exception as exc:
            log.warning("Rejeu : en-tête illisible %s (%s)", first.name, exc)
    else:
        return "RGGB", 0.0, 0
    shift = max(0, 16 - int(hdr.get("BITDEPTH", 16)))
    return (str(hdr.get("BAYERPAT", "RGGB")).strip() or "RGGB",
            float(hdr.get("BLKLEVEL", 0)) * (1 << shift), shift)


class LiveStackController:
    def __init__(self, storage, config: LiveStackConfig | None = None, bl_scale: float = 16.0):
        self.storage = storage
        self.config = config or LiveStackConfig()
        self.bl_scale = bl_scale
        self.engine = LiveStackEngine(self.config, bl_scale=bl_scale)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.mode: str | None = None
        self.last_jpeg: bytes | None = None
        # Dernier stack float (non étiré) — relu par le mode Galaxy, qui
        # applique son filtre de structure sur le stack en cours.
        self.last_rgb: np.ndarray | None = None
        # Étirement d'affichage propre au Live Stack (réglable à chaud ; ne
        # touche que l'aperçu/PNG, jamais le stack ni le FITS linéaires)
        self.stretch = StretchParams()
        # Couleur d'affichage (fond neutre, balance, vert, gradient) : aperçu
        # et PNG du Live Stack seulement — last_rgb et le FITS restent bruts,
        # le mode Galaxy (qui relit last_rgb et ls.stretch) n'en hérite pas.
        self.color = DsoColor()
        self.progress = {"seen": 0, "stacked": 0, "rejected": 0, "total": 0, "unreadable": 0}
        # Fusion HDR par image RAW avant empilement, posée par le mode Galaxy
        # quand il suit le Live (comme Rpicamera2) : (niveaux, poids) ou None.
        self.frame_fusion: tuple[int, tuple[int, ...]] | None = None
        self._fusion_key = None
        self._fusion_lut: np.ndarray | None = None
        self._src_black16 = 0.0   # noir de la source en cours, échelle 16 bits
        self._src_shift = 0       # décalage source → échelle 16 bits
        # Poses brutes de la caméra enregistrées en FITS (option du départ caméra)
        self.raw_rec = None

    def set_frame_fusion(self, levels: int | None, weights=()) -> None:
        """Active (≥ 2 niveaux) ou coupe la fusion par image. Elle vaut pour
        les images suivantes : l'empilement en cours n'est pas recommencé."""
        self.frame_fusion = (int(levels), tuple(int(w) for w in weights)) if levels and levels >= 2 else None

    def _fuse(self, frame: np.ndarray) -> np.ndarray:
        """Image RAW Bayer (H, W) → même format, fusion HDR appliquée."""
        ff = self.frame_fusion
        if ff is None or frame.ndim != 2:
            return frame
        key = (ff, self._src_black16)
        if key != self._fusion_key:
            from backend.processing.hdr_fusion import frame_fusion_lut16
            self._fusion_lut = frame_fusion_lut16(ff[0], ff[1], self._src_black16)
            self._fusion_key = key
        s = self._src_shift
        v16 = (frame.astype(np.uint16) << s) if s else frame
        out = self._fusion_lut[v16]
        return (out >> s) if s else out

    # ── Moteur ───────────────────────────────────────────────────────────
    # "rpicamera3" : moteur Python d'origine (débayérisage + alignement
    # étoiles + mean/kappa-sigma) ; "multicam" : pipeline ciel profond de
    # Multicam exécuté sous Node (voir dso_node.py) — même résultat que les
    # pages Multicam du mode navigateur.
    engine_name = "rpicamera3"

    def use_engine(self, name: str, bayer: str = "RGGB", black16: float = 0.0,
                   input_shift: int = 0) -> None:
        old = self.engine
        if hasattr(old, "close"):
            old.close()
        self.engine_name = name
        if name == "multicam":
            from backend.modes.live_stack.dso_node import DsoNodeEngine
            self.engine = DsoNodeEngine(bayer=bayer, black16=black16, input_shift=input_shift,
                                        opts={"align": False} if self.config.alignment_mode == AlignmentMode.NONE else None)
        else:
            self.engine = LiveStackEngine(self.config, bl_scale=self.bl_scale)

    # ── Live ─────────────────────────────────────────────────────────────
    def start_live(self, camera, save_raw: bool = False, object_name: str = "",
                   raw_mode: str = "live") -> None:
        """save_raw : chaque pose RAW reçue est aussi écrite en FITS dans
        poses/<objet>_<date>/ (voir capture/raw_poses.py)."""
        if self.mode:
            raise RuntimeError("Live Stack déjà actif")
        if self.engine_name == "multicam":
            self.use_engine("multicam", bayer=camera.bayer_pattern,
                            black16=float(camera.profile.black_level))
        self._reset()
        self._src_black16, self._src_shift = float(camera.profile.black_level or 0), 0
        if save_raw:
            from backend.capture.raw_poses import RawPoseRecorder
            self.raw_rec = RawPoseRecorder(self.storage.base, raw_mode, object_name, camera.profile)
        self.mode = "live"
        self._thread = threading.Thread(target=self._live_loop, args=(camera,),
                                        daemon=True, name="live-stack")
        self._thread.start()

    def _live_loop(self, camera) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        rec = self.raw_rec
        try:
            while not stop.is_set():
                arr, meta = camera.capture_raw_array()
                if rec is not None:
                    rec.add(arr, meta)   # brute, avant fusion
                state = self.engine.add_frame(self._fuse(arr))
                self._update(state)
        except Exception:
            log.exception("Boucle Live Stack interrompue")
        finally:
            if rec is not None:
                rec.close()   # poses en attente écrites ; l'état reste affiché
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Rejeu ────────────────────────────────────────────────────────────
    def start_replay(self, path: str, bl_scale: float | None = None) -> None:
        if self.mode:
            raise RuntimeError("Live Stack déjà actif")
        if bl_scale is not None:
            self.bl_scale = bl_scale
        src = Path(path)
        if src.is_file() and src.suffix.lower() in POSE_EXTS:
            src = src.parent   # une pose choisie : tout son dossier est rejoué
            path = str(src)
        if src.is_dir() and any(f.suffix.lower() == ".dng" for f in pose_files(src)):
            self.bl_scale = 16.0   # DNG ramené en 16 bits justifié MSB (read_pose)
            bl_scale = 16.0
        if self.engine_name == "multicam":
            bayer, black16, shift = _replay_bayer_info(Path(path))
            self.use_engine("multicam", bayer=bayer, black16=black16, input_shift=shift)
        elif bl_scale is not None:
            self.engine = LiveStackEngine(self.config, bl_scale=bl_scale)
        self._reset()
        _, self._src_black16, self._src_shift = _replay_bayer_info(src)
        self.mode = "replay"
        self._thread = threading.Thread(target=self._replay_loop, args=(Path(path),),
                                        daemon=True, name="live-replay")
        self._thread.start()

    def _replay_loop(self, path: Path) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            if path.suffix.lower() == ".ser":
                with SerReader(path) as r:
                    self.progress["total"] = r.n_frames
                    for i in range(r.n_frames):
                        if stop.is_set():
                            break
                        frame = r.frame(i)
                        state = (self.engine.add_rgb(frame.astype(np.float32)) if frame.ndim == 3
                                 else self.engine.add_frame(self._fuse(frame.astype(np.uint16))))
                        self._update(state)
            elif path.is_dir():   # dossier de poses FITS/DNG (ciel profond)
                files = pose_files(path)
                self.progress["total"] = len(files)
                for f in files:
                    if stop.is_set():
                        break
                    try:
                        data = read_pose(f)
                    except Exception as exc:
                        # Pose illisible (copie tronquée, secteur défectueux
                        # de la clé, fichier non RAW) : sautée, pas fatale
                        log.warning("Rejeu : pose illisible sautée %s (%s)", f.name, exc)
                        self.progress["unreadable"] = self.progress.get("unreadable", 0) + 1
                        self.progress["seen"] += 1
                        continue
                    if data.ndim == 2:   # mono/Bayer → traité comme RAW
                        state = self.engine.add_frame(self._fuse(data.astype(np.uint16)))
                    else:
                        state = self.engine.add_rgb(data.astype(np.float32))
                    self._update(state)
        except Exception:
            log.exception("Rejeu Live Stack interrompu")
        finally:
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Affichage + état ─────────────────────────────────────────────────
    def _update(self, state) -> None:
        self.progress["seen"] += 1
        self.progress["stacked"] = state.num_stacked
        if not state.last_accepted:
            self.progress["rejected"] += 1
        if state.stack_rgb is not None:
            self.last_rgb = state.stack_rgb
        if state.stack_rgb is not None and self.progress["seen"] % 2 == 0:
            self._render(state.stack_rgb)

    def _render(self, rgb: np.ndarray) -> np.ndarray:
        """Étire le stack avec les réglages courants → aperçu JPEG."""
        bgr = cv2.cvtColor(self._display_u8(rgb), cv2.COLOR_RGB2BGR)
        ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if ok:
            with self._lock:
                self.last_jpeg = buf.tobytes()
        return bgr

    def _display_f32(self, rgb: np.ndarray) -> np.ndarray:
        """Stack linéaire → RGB float [0, 1] affiché : couleur linéaire
        (gradient, fond neutre, balance), étirement, puis retrait du vert.
        Float : Galaxy filtre ce rendu sans quantification 8 bits."""
        return self.color.render(rgb, self.stretch)

    def _display_u8(self, rgb: np.ndarray) -> np.ndarray:
        return to_u8(self._display_f32(rgb))

    def set_color(self, **kwargs) -> dict:
        """Change la couleur d'affichage et ré-affiche le dernier stack."""
        self.color.update(**kwargs)
        rgb = self.last_rgb
        if rgb is not None:
            self._render(rgb)
        return self.color.as_dict()

    def set_stretch(self, **kwargs) -> dict:
        """Change l'étirement et ré-affiche tout de suite le dernier stack
        (utile aussi une fois l'empilement arrêté)."""
        self.stretch.update(**kwargs)
        rgb = self.last_rgb
        if rgb is not None:
            self._render(rgb)
        return self.stretch.as_dict()

    def save(self, formats=("png", "fits")) -> dict:
        """PNG étiré (réglages courants) et/ou FITS RGB float32 linéaire."""
        rgb = self.last_rgb
        if rgb is None:
            raise RuntimeError("aucun stack à sauver")
        from backend.capture.fits_writer import write_stack_fits

        base = self.storage.stack_path("live", "png")
        out = {}
        if "png" in formats:
            cv2.imwrite(str(base), cv2.cvtColor(self._display_u8(rgb), cv2.COLOR_RGB2BGR))
            out["png"] = str(base.relative_to(self.storage.base))
        if "fits" in formats:
            fits_path = base.with_suffix(".fits")
            # Échelle d'entrée : [0,65535] en live (MSB ×16), ÷16/bl_scale en rejeu
            full = 65535.0 if self.engine_name == "multicam" else 65535.0 * self.bl_scale / 16.0
            from backend.astrometry.fits_wcs import solve_cards
            write_stack_fits(fits_path, rgb, full_scale=full, cards=solve_cards(rgb),
                             nstack=self.progress["stacked"], stackmod="live")
            out["fits"] = str(fits_path.relative_to(self.storage.base))
        return out

    def status(self) -> dict:
        rec = self.raw_rec
        return {"mode": self.mode, "active": self.mode is not None,
                "progress": dict(self.progress),
                "raw": None if rec is None else rec.status(self.storage.base),
                "accepted": self.engine.accepted, "rejected": self.engine.rejected,
                "engine": self.engine_name,
                "report": getattr(self.engine, "last_report", None),
                "stretch": self.stretch.as_dict(),
                "color": self.color.as_dict(),
                "frame_fusion": None if self.frame_fusion is None else
                {"levels": self.frame_fusion[0], "weights": list(self.frame_fusion[1])}}

    def release(self) -> None:
        """Libère le moteur (accumulateurs, processus Node du moteur
        Multicam) en gardant le dernier stack (last_rgb : aperçu et
        sauvegarde restent possibles) — appelé quand un autre mode démarre."""
        if self.mode is None:
            self.engine.reset()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)
        # Thread encore occupé (stack long) : la reprise attend sa fin
        self.mode = "stopping" if self._thread is not None and self._thread.is_alive() else None

    def _reset(self) -> None:
        self._stop = threading.Event()
        self.raw_rec = None
        self.engine.reset()
        self.color.reset()
        self.last_jpeg = None
        self.last_rgb = None
        self.progress = {"seen": 0, "stacked": 0, "rejected": 0, "total": 0, "unreadable": 0}

"""Contrôleur Lucky Stack — relie le moteur à deux sources et à l'UI.

Deux entrées pour le même moteur (LuckyStackRawEngine) :
  - **live** : un thread capture des frames RAW de la caméra et les ingère.
  - **rejeu** : un thread lit un fichier SER (vidéos planétaires déjà
    capturées) et ingère ses frames — le chemin le plus testable, et celui
    qui traite les SER existants sans attendre le ciel.

Le contrôleur gère le cycle de vie (start/stop), reconstruit le stack
périodiquement (live) ou en fin de fichier (rejeu), produit un JPEG étiré
pour l'affichage, et sauve le résultat (PNG + FITS) dans le stockage.
"""
from __future__ import annotations

import io
import logging
import threading
import time

import cv2
import numpy as np

from backend.capture.ser import SerReader
from backend.modes.lucky_stack.engine import LuckyStackRawEngine, StackResult
from backend.processing.stretch import StretchParams, stretch_u8
from backend.processing.wavelets import apply_wavelets

log = logging.getLogger(__name__)


def stretch_to_u8(rgb: np.ndarray, black_pct: float = 1.0,
                  white_pct: float = 99.8, gamma: float = 0.5) -> np.ndarray:
    """RGB float (échelle quelconque) → RGB uint8 étiré (percentile + gamma,
    voir backend/processing/stretch.py)."""
    return stretch_u8(rgb, StretchParams(method="gamma", black_pct=black_pct,
                                         white_pct=white_pct, gamma=gamma))


def stretch_for_display(rgb: np.ndarray, black_pct: float = 1.0,
                        white_pct: float = 99.8, gamma: float = 0.5) -> bytes:
    """RGB float32 [0,65535] → JPEG 8-bit affichable (voir stretch_to_u8)."""
    img8 = stretch_to_u8(rgb, black_pct, white_pct, gamma)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(img8, cv2.COLOR_RGB2BGR),
                           [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else b""


class LuckyStackController:
    def __init__(self, storage, bit_depth: int = 12, bl_scale: float = 16.0,
                 search_radius: int = 16, buffer_size: int = 50):
        self.storage = storage
        self._engine_kwargs = dict(bit_depth=bit_depth, bl_scale=bl_scale,
                                   search_radius=search_radius, buffer_size=buffer_size)
        self.engine = LuckyStackRawEngine(**self._engine_kwargs)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.mode: str | None = None          # 'live' | 'replay' | None
        self.ser_path = None                  # SER enregistré en live (si demandé)
        self.last_result: StackResult | None = None
        self.last_jpeg: bytes | None = None
        self.progress = {"ingested": 0, "total": 0, "stacks": 0}
        # Accentuation par ondelettes (aperçu + PNG seulement, FITS brut) :
        # mêmes réglages que la page Lucky de Multicam (4 couches 0-10,
        # débruitage de la couche 1 en × bruit).
        self.wavelets = [0.0, 0.0, 0.0, 0.0]
        self.wavelet_denoise = 0.0

    # ── Live ─────────────────────────────────────────────────────────────
    def start_live(self, camera, restack_interval_s: float = 5.0,
                   record_ser: bool = False) -> None:
        """`record_ser` : enregistre aussi un SER des frames RAW de la session
        (dans videos/<date>/) → la session reste re-traitable hors ligne."""
        if self.mode:
            raise RuntimeError("Lucky Stack déjà actif")
        self._reset()
        self.mode = "live"
        self.ser_path = None
        self._thread = threading.Thread(
            target=self._live_loop, args=(camera, restack_interval_s, record_ser),
            daemon=True, name="lucky-live")
        self._thread.start()

    def _live_loop(self, camera, restack_interval_s: float, record_ser: bool) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        from backend.capture.ser import SerWriter

        last_stack = 0.0
        stack_s = 0.0
        writer = None
        try:
            if record_ser:
                mode = camera.current_raw_mode
                bits = 12 if "12" in mode.format else (10 if "10" in mode.format else 16)
                from backend.capture.video import _BAYER_TO_COLOR_ID
                w, h = mode.delivered_size
                self.ser_path = self.storage.video_path("ser")
                writer = SerWriter(self.ser_path, w, h, bit_depth=bits,
                                   color_id=_BAYER_TO_COLOR_ID.get(mode.bayer, 8))
                shift = max(0, 16 - bits)   # MSB-justifié → vraies valeurs (voir video.py)
            while not stop.is_set():
                arr, _meta = camera.capture_raw_array()
                self.engine.add_frame(arr)
                if writer is not None:
                    writer.add_frame((arr >> shift).astype(np.uint16) if shift else arr)
                self.progress["ingested"] += 1
                # Restack au plus toutes les 2× la durée du dernier stack :
                # un stack de 12 s (scène sans planète, milliers d'AP) toutes
                # les 5 s tenait sinon le CPU à 100 % en continu.
                if self.engine.ready() and time.monotonic() - last_stack >= max(restack_interval_s, 2 * stack_s):
                    t0 = time.monotonic()
                    self._do_stack()
                    stack_s = time.monotonic() - t0
                    last_stack = time.monotonic()
        except Exception:
            log.exception("Boucle Lucky live interrompue")
        finally:
            if writer is not None:
                writer.close()
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Rejeu fichier SER ────────────────────────────────────────────────
    def start_replay(self, ser_path: str, bl_scale: float | None = None) -> None:
        if self.mode:
            raise RuntimeError("Lucky Stack déjà actif")
        self._reset()
        # Profondeur réelle du fichier : elle fixe la pleine échelle du filtre
        # de contraste des AP (un SER 8 bits jugé sur 4095 ne gardait presque
        # aucun AP et retombait sur toute la grille, ciel noir compris).
        with SerReader(ser_path) as r:
            self._engine_kwargs["bit_depth"] = r.header.bit_depth
        if bl_scale is not None:
            self._engine_kwargs["bl_scale"] = bl_scale
        self.engine = LuckyStackRawEngine(**self._engine_kwargs)
        self.mode = "replay"
        self._thread = threading.Thread(
            target=self._replay_loop, args=(ser_path,), daemon=True, name="lucky-replay")
        self._thread.start()

    def _replay_loop(self, ser_path: str) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            with SerReader(ser_path) as r:
                self.progress["total"] = r.n_frames
                # Échelle d'entrée : un SER 8-bit externe n'est pas pré-décalé
                # (bl_scale=1), notre capteur 12-bit MSB-justifié l'est (×16).
                for i in range(r.n_frames):
                    if stop.is_set():
                        break
                    frame = r.frame(i)
                    if frame.ndim == 3:   # SER couleur déjà débayérisé (ex. Rpicamera2)
                        self.engine.add_rgb_frame(frame)
                    else:
                        self.engine.add_frame(frame.astype(np.uint16))
                    self.progress["ingested"] = i + 1
            if self.engine.ready():
                self._do_stack()
        except Exception:
            log.exception("Rejeu Lucky interrompu")
        finally:
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Stack + sauvegarde ───────────────────────────────────────────────
    def _do_stack(self) -> None:
        result = self.engine.build_stack()
        jpeg = stretch_for_display(self._rendered(result.rgb))
        with self._lock:
            self.last_result = result
            self.last_jpeg = jpeg
            self.progress["stacks"] += 1

    def _rendered(self, rgb: np.ndarray) -> np.ndarray:
        """Stack linéaire → stack accentué (ondelettes) pour l'aperçu/PNG."""
        return apply_wavelets(rgb, self.wavelets, self.wavelet_denoise)

    def set_wavelets(self, amounts=None, denoise=None) -> dict:
        """Change l'accentuation et ré-affiche tout de suite le dernier stack
        (sans le refaire)."""
        if amounts is not None:
            self.wavelets = [float(a) for a in amounts][:4] + [0.0] * (4 - len(amounts[:4]))
        if denoise is not None:
            self.wavelet_denoise = float(denoise)
        with self._lock:
            result = self.last_result
        if result is not None:
            jpeg = stretch_for_display(self._rendered(result.rgb))
            with self._lock:
                self.last_jpeg = jpeg
        return {"wavelets": self.wavelets, "denoise": self.wavelet_denoise}

    def save(self, formats=("png", "fits")) -> dict:
        """Sauve le dernier stack : PNG (aperçu étiré + ondelettes) et/ou
        FITS RGB float32 linéaire (retraitement). Chemins relatifs."""
        with self._lock:
            result = self.last_result
        if result is None:
            raise RuntimeError("aucun stack à sauver")
        from backend.capture.fits_writer import write_stack_fits

        base = self.storage.stack_path("lucky", "png")
        out = {}
        if "png" in formats:
            cv2.imwrite(str(base), cv2.cvtColor(stretch_to_u8(self._rendered(result.rgb)), cv2.COLOR_RGB2BGR))
            out["png"] = str(base.relative_to(self.storage.base))
        if "fits" in formats:
            fits_path = base.with_suffix(".fits")
            write_stack_fits(fits_path, result.rgb, full_scale=65535.0, nstack=result.n_frames,
                             stackmod="lucky")
            out["fits"] = str(fits_path.relative_to(self.storage.base))
        return out

    def status(self) -> dict:
        with self._lock:
            r = self.last_result
        return {
            "mode": self.mode,
            "active": self.mode is not None,
            "progress": dict(self.progress),
            "pool": self.engine.pool_size,
            "last": None if r is None else {
                "n_frames": r.n_frames, "n_aps": r.n_aps,
                "mean_quality": round(r.mean_quality, 3), "elapsed_ms": round(r.elapsed_ms),
            },
            "wavelets": self.wavelets, "wavelet_denoise": self.wavelet_denoise,
        }

    def release(self) -> None:
        """Libère le pool (jusqu'à plusieurs centaines de Mo) en gardant le
        dernier stack affiché/sauvable — appelé quand un autre mode démarre."""
        if self.mode is None:
            self.engine.clear()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)
        # Thread encore occupé (stack long) : la reprise attend sa fin
        self.mode = "stopping" if self._thread is not None and self._thread.is_alive() else None

    def _reset(self) -> None:
        self._stop = threading.Event()
        self.engine.clear()
        self.last_result = None
        self.last_jpeg = None
        self.progress = {"ingested": 0, "total": 0, "stacks": 0}

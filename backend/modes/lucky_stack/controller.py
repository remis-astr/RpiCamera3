"""Contrôleur Lucky Stack — relie le moteur à deux sources et à l'UI.

Deux entrées pour le même moteur (LuckyStackRawEngine) :
  - **live** : un thread capture des frames RAW de la caméra et les ingère.
  - **rejeu** : un thread lit un fichier SER (vidéos planétaires déjà
    capturées) et ingère ses frames — le chemin le plus testable, et celui
    qui traite les SER existants sans attendre le ciel.

Le contrôleur gère le cycle de vie (start/stop), reconstruit le stack
périodiquement (live) ou en fin de fichier (rejeu), produit un JPEG étiré
pour l'affichage (ondelettes + étirement réglables), et sauve le résultat
(PNG + FITS) dans le stockage.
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
from backend.processing.color import clahe_u8, gray_world_gains, saturate_u8
from backend.processing.stretch import StretchParams, stretch_u8
from backend.processing.wavelets import apply_wavelets

log = logging.getLogger(__name__)


def jpeg_of(img8: np.ndarray) -> bytes:
    """RGB uint8 → JPEG affichable."""
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(img8, cv2.COLOR_RGB2BGR),
                           [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else b""


class LuckyStackController:
    def __init__(self, storage, bit_depth: int = 12, bl_scale: float = 16.0,
                 search_radius: int = 8, buffer_size: int = 50):
        self.storage = storage
        self._engine_kwargs = dict(bit_depth=bit_depth, bl_scale=bl_scale,
                                   search_radius=search_radius, buffer_size=buffer_size,
                                   cumulative=False, keep_percent=20.0, target="auto")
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
        # Étirement d'affichage propre au planétaire (aperçu + PNG, FITS brut)
        self.stretch = StretchParams()
        # Balance des blancs du stack (gains R/B sur le linéaire, aperçu +
        # PNG ; FITS brut). Le RAW n'en a aucune : sans elle tout tire au vert.
        self.wb_r = 1.0
        self.wb_b = 1.0
        self.wb_auto = True         # recalculée sur l'objet à chaque stack
        # Saturation et contraste local CLAHE, après l'étirement (aperçu + PNG)
        self.saturation = 1.0
        self.clahe_clip = 0.0       # 0 = désactivé
        self.clahe_tiles = 8
        # Suivi de la planète par la fenêtre du capteur (live, crop seulement)
        self.track = False
        self.tracker = None

    # ── Live ─────────────────────────────────────────────────────────────
    def start_live(self, camera, restack_interval_s: float = 5.0,
                   record_ser: bool = False, track: bool | None = None) -> None:
        """`record_ser` : enregistre aussi un SER des frames RAW de la session
        (dans videos/<date>/) → la session reste re-traitable hors ligne.
        `track` : la fenêtre du capteur suit la planète (crop_tracker.py)."""
        if self.mode:
            raise RuntimeError("Lucky Stack déjà actif")
        self._reset()
        from backend.modes.lucky_stack.crop_tracker import CropTracker
        if track is not None:
            self.track = bool(track)
        self.tracker = CropTracker(camera, lambda: self.engine.target)
        self.tracker.set_enabled(self.track)
        self.mode = "live"
        self.ser_path = None
        self._thread = threading.Thread(
            target=self._live_loop, args=(camera, restack_interval_s, record_ser),
            daemon=True, name="lucky-live")
        self._thread.start()

    def _live_loop(self, camera, restack_interval_s: float, record_ser: bool) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        from backend.capture.ser import SerWriter, sensor_unix

        writer = None
        ingest_done = threading.Event()
        stacker = self._start_stacker(ingest_done, restack_interval_s)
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
                arr, meta = camera.capture_raw_array()
                if not self.tracker.on_frame(arr):
                    continue        # juste après un déplacement de la fenêtre
                self.engine.add_frame(arr)
                if writer is not None:
                    writer.add_frame((arr >> shift).astype(np.uint16) if shift else arr,
                                     sensor_unix(meta.sensor_timestamp_ns))
                self.progress["ingested"] += 1
        except Exception:
            log.exception("Boucle Lucky live interrompue")
        finally:
            if writer is not None:
                writer.close()
            ingest_done.set()        # le fil de stack fait le stack final
            stacker.join()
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
        ingest_done = threading.Event()
        stacker = self._start_stacker(ingest_done, 5.0)
        try:
            with SerReader(ser_path) as r:
                self.progress["total"] = r.n_frames
                # Échelle d'entrée : un SER 8-bit externe n'est pas pré-décalé
                # (bl_scale=1), notre capteur 12-bit MSB-justifié l'est (×16).
                for i in range(r.n_frames):
                    if stop.is_set():
                        break
                    # Cumul : on attend que le lot complet soit empilé (un
                    # fichier se lit plus vite qu'il ne s'empile, et chaque
                    # lot doit garder sa taille)
                    while self.engine.batch_ready() and not stop.is_set():
                        time.sleep(0.005)
                    frame = r.frame(i)
                    if frame.ndim == 3:   # SER couleur déjà débayérisé (ex. Rpicamera2)
                        self.engine.add_rgb_frame(frame)
                    else:
                        self.engine.add_frame(frame.astype(np.uint16))
                    self.progress["ingested"] = i + 1
        except Exception:
            log.exception("Rejeu Lucky interrompu")
        finally:
            ingest_done.set()
            stacker.join()
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Stack (fil dédié) + sauvegarde ───────────────────────────────────
    def _start_stacker(self, ingest_done: threading.Event, restack_interval_s: float) -> threading.Thread:
        t = threading.Thread(target=self._stack_loop, args=(ingest_done, restack_interval_s),
                             daemon=True, name="lucky-stack")
        t.start()
        return t

    def _stack_loop(self, ingest_done: threading.Event, restack_interval_s: float) -> None:
        """Empile à côté de l'acquisition, qui ne s'arrête donc plus pendant
        un stack (Halide et OpenCV relâchent le GIL). À la fin de
        l'acquisition (Stop, fin du SER) : dernier stack, avec tout ce qui a
        été reçu jusque-là."""
        last_stack = 0.0
        stack_s = 0.0
        try:
            while not ingest_done.is_set():
                if self.engine.cumulative:
                    if self.engine.batch_ready():
                        self._do_flush()
                        continue
                # Élite : restack au plus toutes les 2× la durée du dernier
                # stack (un stack de 12 s toutes les 5 s tenait le CPU à 100 %)
                elif self.engine.ready() and time.monotonic() - last_stack >= max(restack_interval_s, 2 * stack_s):
                    t0 = time.monotonic()
                    self._do_stack()
                    stack_s = time.monotonic() - t0
                    last_stack = time.monotonic()
                    continue
                ingest_done.wait(0.05)
            if self.engine.cumulative:
                self._do_flush()      # lot partiel en cours
            elif self.engine.ready():
                self._do_stack()
        except Exception:
            log.exception("Stack Lucky interrompu")

    def _publish(self, result) -> None:
        if self.wb_auto:
            self.wb_r, self.wb_b = gray_world_gains(result.rgb)
        jpeg = jpeg_of(self._display_u8(result.rgb))
        with self._lock:
            self.last_result = result
            self.last_jpeg = jpeg
            self.progress["stacks"] += 1

    def _do_stack(self) -> None:
        self._publish(self.engine.build_stack())

    def _do_flush(self) -> None:
        result = self.engine.flush_batch()
        if result is not None:
            self._publish(result)

    def set_pool(self, buffer_size: int, keep_percent: float | None = None) -> dict:
        """Taille du pool (élite) ou du lot (cumul), aussi pendant le live."""
        self._engine_kwargs["buffer_size"] = buffer_size
        if keep_percent is not None:
            self._engine_kwargs["keep_percent"] = keep_percent
        self.engine.resize_pool(buffer_size, keep_percent)
        return self._pool_status()

    def set_target(self, target: str) -> str:
        """Cible (recentrage) : auto, disc (planète entière) ou surface (Lune,
        Soleil en gros plan) ; s'applique dès le stack suivant, aussi en live."""
        self._engine_kwargs["target"] = target
        self.engine.target = target
        return target

    def set_track(self, on: bool) -> dict:
        """Suivi de la planète par la fenêtre, activable pendant le live."""
        self.track = bool(on)
        if self.tracker is not None:
            self.tracker.set_enabled(self.track)
        return self._track_status()

    def _track_status(self) -> dict:
        if self.tracker is None or self.mode != "live":
            return {"enabled": self.track, "state": "arrêté"}
        return self.tracker.status()

    def _pool_status(self) -> dict:
        e = self.engine
        return {"method": "cumul" if e.cumulative else "elite", "capacity": e.buffer_size,
                "requested": e.requested_buffer, "memory_capped": e.memory_capped,
                "batch_size": e.batch_size, "keep_percent": e.keep_percent,
                "batches": e.cum_batches, "cum_frames": e.cum_frames}

    def _display_u8(self, rgb: np.ndarray) -> np.ndarray:
        """Stack linéaire → accentué (ondelettes) → étiré → saturation →
        CLAHE, pour l'aperçu/PNG."""
        if self.wb_r != 1.0 or self.wb_b != 1.0:
            rgb = rgb * np.float32([self.wb_r, 1.0, self.wb_b])
        img8 = stretch_u8(apply_wavelets(rgb, self.wavelets, self.wavelet_denoise), self.stretch)
        return clahe_u8(saturate_u8(img8, self.saturation), self.clahe_clip, self.clahe_tiles)

    def _redisplay(self) -> None:
        """Ré-affiche le dernier stack avec les réglages courants (sans le refaire)."""
        with self._lock:
            result = self.last_result
        if result is not None:
            jpeg = jpeg_of(self._display_u8(result.rgb))
            with self._lock:
                self.last_jpeg = jpeg

    def set_wavelets(self, amounts=None, denoise=None) -> dict:
        """Change l'accentuation et ré-affiche tout de suite le dernier stack
        (sans le refaire)."""
        if amounts is not None:
            self.wavelets = [float(a) for a in amounts][:4] + [0.0] * (4 - len(amounts[:4]))
        if denoise is not None:
            self.wavelet_denoise = float(denoise)
        self._redisplay()
        return {"wavelets": self.wavelets, "denoise": self.wavelet_denoise}

    def set_color(self, saturation=None, clahe_clip=None, clahe_tiles=None) -> dict:
        """Saturation / CLAHE, ré-affichage immédiat du dernier stack."""
        if saturation is not None:
            self.saturation = float(saturation)
        if clahe_clip is not None:
            self.clahe_clip = float(clahe_clip)
        if clahe_tiles is not None:
            self.clahe_tiles = int(clahe_tiles)
        self._redisplay()
        return self._color_status()

    def set_wb(self, r=None, b=None, auto=None, once=False) -> dict:
        """Gains R/B manuels (désactivent l'auto), auto à chaque stack, ou
        calcul ponctuel sur le dernier stack — ré-affichage immédiat."""
        if auto is not None:
            self.wb_auto = bool(auto)
        if r is not None or b is not None:
            self.wb_auto = False
            self.wb_r = float(r) if r is not None else self.wb_r
            self.wb_b = float(b) if b is not None else self.wb_b
        with self._lock:
            result = self.last_result
        if result is not None and (once or self.wb_auto):
            self.wb_r, self.wb_b = gray_world_gains(result.rgb)
        self._redisplay()
        return self._color_status()

    def _color_status(self) -> dict:
        return {"saturation": self.saturation, "clahe_clip": self.clahe_clip,
                "clahe_tiles": self.clahe_tiles, "wb_r": round(self.wb_r, 3),
                "wb_b": round(self.wb_b, 3), "wb_auto": self.wb_auto}

    def set_stretch(self, **kwargs) -> dict:
        """Change l'étirement et ré-affiche tout de suite le dernier stack."""
        self.stretch.update(**kwargs)
        self._redisplay()
        return self.stretch.as_dict()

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
            cv2.imwrite(str(base), cv2.cvtColor(self._display_u8(result.rgb), cv2.COLOR_RGB2BGR))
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
            "pool_cfg": self._pool_status(),
            "last": None if r is None else {
                "n_frames": r.n_frames, "n_aps": r.n_aps,
                "mean_quality": round(r.mean_quality, 3), "elapsed_ms": round(r.elapsed_ms),
                "recenter": r.recenter,
            },
            "target": self.engine.target,
            "track": self._track_status(),
            "wavelets": self.wavelets, "wavelet_denoise": self.wavelet_denoise,
            "stretch": self.stretch.as_dict(),
            "color": self._color_status(),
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

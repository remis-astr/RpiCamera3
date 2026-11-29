"""Contrôleur JSK Live — mode d'ENREGISTREMENT VIDÉO du flux HDR+débruité.

JSK Live n'est pas qu'un aperçu : c'est un mode qui ENREGISTRE une vidéo du
résultat traité (HDR single-frame + debayer + denoise + LUT), image par image,
dans un MP4. Deux usages :
  - **live** : enregistre le flux caméra traité en direct → MP4.
  - **rejeu/rendu** : prend un SER RAW déjà capturé, le traite frame par frame
    et en produit un MP4 HDR+débruité ("re-rendu" d'une capture).
Un aperçu JPEG de la dernière frame traitée est aussi exposé pour l'UI.

Le processeur travaille sur l'échelle 16 bits. Chemin live : le flux raw y est
déjà (12 bits justifié MSB, ou ClearHDR vrai 16 bits), noir du profil capteur.
Rejeu SER : les valeurs sont vraies à la profondeur du header → on monte
(<< (16-bits)) ; noir estimé sur la première image.
"""
from __future__ import annotations

import logging
import threading
import time

import cv2
import numpy as np

from backend.capture.ser import SerReader, unix_from_ticks
from backend.processing.timestamp import draw_timestamp
from backend.modes.jsk_live.engine import JSKLiveProcessor

log = logging.getLogger(__name__)


class JSKController:
    def __init__(self, storage):
        self.storage = storage
        self.processor = JSKLiveProcessor()
        self.processor.bayer_pattern = cv2.COLOR_BayerBG2RGB  # RGGB (IMX585)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.mode: str | None = None
        self.last_jpeg: bytes | None = None
        self.progress = {"frames": 0, "written": 0, "total": 0}
        self._src_bits = 12   # profondeur réelle de la source (FITS)
        self._jpeg_for = None   # image dont last_jpeg est l'encodage (aperçu paresseux)
        self._writer = None            # cv2.VideoWriter du MP4 de sortie
        self.out_path = None
        # Live : aperçu seul (régler en voyant l'effet) ou aperçu + MP4 ;
        # basculable pendant le live sans l'interrompre (set_recording).
        self.recording = False
        self.last_rgb: np.ndarray | None = None   # dernière image traitée (PNG)
        self._last_meta = None                    # FrameMeta caméra (en-tête FITS)
        self.timestamp = True                     # date/heure incrustées dans le MP4

    def configure(self, **kwargs) -> None:
        p = self.processor
        p.configure(**kwargs)
        if kwargs.get("timestamp") is not None:
            self.timestamp = bool(kwargs["timestamp"])
        if any(k in kwargs for k in ("color_enabled", "r_gain", "g_gain", "b_gain", "contrast")):
            p.set_color(**{k: kwargs[k] for k in ("color_enabled", "r_gain", "g_gain", "b_gain", "contrast")
                           if k in kwargs and kwargs[k] is not None})

    def _open_writer(self, w: int, h: int, fps: float) -> None:
        self.out_path = self.storage.video_path("mp4")
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        self._writer = cv2.VideoWriter(str(self.out_path), fourcc, max(1.0, fps), (w, h))
        if not self._writer.isOpened():
            self._writer = None
            log.error("VideoWriter JSK non ouvert (%s)", self.out_path)

    def _close_writer(self) -> None:
        if self._writer is not None:
            self._writer.release()
            self._writer = None

    # ── Live (enregistre le flux traité) ─────────────────────────────────
    def start_live(self, camera, fps: float = 25.0, record: bool = True) -> None:
        if self.mode:
            raise RuntimeError("JSK déjà actif")
        self._reset()
        self.recording = record
        # Flux live déjà sur l'échelle 16 bits (12 bits ×16 ou ClearHDR)
        self.processor.black = float(camera.profile.black_level or 0)
        self._src_bits = camera.raw_bits
        self.mode = "live"
        self._fps = fps
        self._thread = threading.Thread(target=self._live_loop, args=(camera,),
                                        daemon=True, name="jsk-live")
        self._thread.start()

    def _live_loop(self, camera) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            while not stop.is_set():
                arr, meta = camera.capture_raw_array()
                self._last_meta = meta
                t0 = time.perf_counter()
                self.processor.add_raw_frame(arr)
                self.progress["frames"] += 1
                rgb = self.processor.process_current()
                self._timing(t0)
                if rgb is not None:
                    if self.recording and self._writer is None:
                        self._open_writer(rgb.shape[1], rgb.shape[0], self._fps)
                    elif not self.recording and self._writer is not None:
                        self._close_writer()   # MP4 finalisé, l'aperçu continue
                    self._emit(rgb, meta.wall_time)
        except Exception:
            log.exception("Boucle JSK interrompue")
        finally:
            self._close_writer()
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Rejeu/rendu SER → MP4 traité ─────────────────────────────────────
    def start_replay(self, ser_path: str, fps: float = 25.0) -> None:
        if self.mode:
            raise RuntimeError("JSK déjà actif")
        self._reset()
        self.recording = True
        self.mode = "replay"
        self._fps = fps
        self._thread = threading.Thread(target=self._replay_loop, args=(ser_path,),
                                        daemon=True, name="jsk-replay")
        self._thread.start()

    def _replay_loop(self, ser_path: str) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            with SerReader(ser_path) as r:
                self.progress["total"] = r.n_frames
                # Un SER stocke les VRAIES valeurs à sa profondeur (pas de
                # MSB-justification) : on monte sur l'échelle 16 bits du moteur.
                # Noir inconnu (pas dans l'en-tête) : 0,5e centile de la 1re
                # image, plafonné au noir IMX585 (3200 sur 16 bits).
                self._src_bits = r.header.bit_depth
                up = max(0, 16 - r.header.bit_depth)
                stamps = r.timestamps()   # pas de 100 ns UTC depuis l'an 1, ou None
                for i in range(r.n_frames):
                    if stop.is_set():
                        break
                    frame = r.frame(i)
                    if frame.ndim == 3:   # SER couleur : pas d'entrée RAW pour JSK
                        break
                    f16 = (frame.astype(np.uint16) << up) if up else frame.astype(np.uint16)
                    if i == 0:
                        self.processor.black = min(3200.0, float(np.percentile(f16, 0.5)))
                    t0 = time.perf_counter()
                    self.processor.add_raw_frame(f16)
                    self.progress["frames"] = i + 1
                    rgb = self.processor.process_current()
                    self._timing(t0)
                    if rgb is not None:
                        if self._writer is None:
                            self._open_writer(rgb.shape[1], rgb.shape[0], self._fps)
                        self._emit(rgb, unix_from_ticks(stamps[i]) if stamps and stamps[i] else None)
        except Exception:
            log.exception("Rejeu JSK interrompu")
        finally:
            self._close_writer()
            if self._thread is threading.current_thread():
                self.mode = None

    def _timing(self, t0: float) -> None:
        """Temps de traitement par image (accumulation → RGB), lissé."""
        ms = (time.perf_counter() - t0) * 1000
        prev = self.progress.get("ms")
        self.progress["ms"] = round(ms if prev is None else 0.9 * prev + 0.1 * ms, 1)

    # ── Écriture vidéo + aperçu ──────────────────────────────────────────
    def set_recording(self, on: bool) -> None:
        """Démarre/arrête l'enregistrement MP4 pendant un live (aperçu continu)."""
        self.recording = bool(on)

    def _emit(self, rgb: np.ndarray, unix_s: float | None = None) -> None:
        """Écrit une frame traitée dans le MP4 (si enregistrement), avec la
        date/heure de prise incrustée (SER sans horodatage : pas d'incrustation,
        l'heure du rendu serait trompeuse). L'aperçu et le PNG restent sans
        texte. L'aperçu JPEG est encodé à la demande (jpeg()) : 91 ms par
        image en 4K, payés seulement quand l'interface regarde."""
        self.last_rgb = rgb
        if self._writer is not None:
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            if self.timestamp and unix_s:
                draw_timestamp(bgr, unix_s)
            self._writer.write(bgr)
            self.progress["written"] += 1

    def jpeg(self) -> bytes | None:
        """JPEG de la dernière image traitée, encodé une fois par image."""
        rgb = self.last_rgb
        if rgb is None:
            return None
        with self._lock:
            if self._jpeg_for is not rgb:
                ok, buf = cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                                       [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    self.last_jpeg, self._jpeg_for = buf.tobytes(), rgb
            return self.last_jpeg

    def save(self, formats=("png", "fits")) -> dict:
        """PNG = image traitée affichée ; FITS = image RAW empilée linéaire
        (avant HDR/débruitage/LUT), pour retraitement."""
        out = {}
        if "png" in formats:
            rgb = self.last_rgb
            if rgb is None:
                raise RuntimeError("aucune image à sauver")
            path = self.storage.stack_path("jsk", "png")
            cv2.imwrite(str(path), cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
            out["png"] = str(path.relative_to(self.storage.base))
        if "fits" in formats:
            from types import SimpleNamespace

            from backend.capture.fits_writer import true_values, write_fits
            raw = self.processor.current_raw_mean()
            if raw is None:
                raise RuntimeError("aucune image RAW à sauver")
            m = self._last_meta
            bits = self._src_bits
            meta = SimpleNamespace(
                exposure_us=getattr(m, "exposure_us", 0), gain=getattr(m, "gain", 0.0),
                hcg=getattr(m, "hcg", None), e_per_unit=getattr(m, "e_per_unit", None),
                bayer=getattr(m, "bayer", "RGGB"), sensor=getattr(m, "sensor", "imx585"), bits=bits)
            path = self.storage.stack_path("jsk", "fits")
            path.write_bytes(write_fits(true_values(raw, bits), meta,
                                        black_level=round(self.processor.black) >> (16 - bits)))
            out["fits"] = str(path.relative_to(self.storage.base))
        return out

    def status(self) -> dict:
        p = self.processor
        return {"mode": self.mode, "active": self.mode is not None, "recording": self.recording,
                "progress": dict(self.progress),
                "out": None if self.out_path is None else str(self.out_path.relative_to(self.storage.base)),
                "params": {"accum_mode": p.accum_mode, "stack_count": p.stack_count,
                           "ema_enabled": p.ema_enabled, "ema_alpha": p.ema_alpha, "src_bits": self._src_bits, "hdr_levels": p.hdr_levels,
                           "hdr_weights": p.hdr_weights[:p.hdr_levels], "black": p.black,
                           "denoise_type": p.denoise_type, "denoise_strength": p.denoise_strength}}

    def release(self) -> None:
        """Libère les tampons d'empilement (mode cumulatif) — appelé quand un
        autre mode démarre."""
        if self.mode is None:
            self.processor.clear_buffer()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)
        self._close_writer()
        # Thread encore occupé (stack long) : la reprise attend sa fin
        self.mode = "stopping" if self._thread is not None and self._thread.is_alive() else None

    def _reset(self) -> None:
        self._stop = threading.Event()
        self.processor.clear_buffer()
        self._close_writer()
        self.last_jpeg = None
        self._jpeg_for = None
        self.last_rgb = None
        self.out_path = None
        self.progress = {"frames": 0, "written": 0, "total": 0}

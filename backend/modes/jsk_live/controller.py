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

from pathlib import Path

from backend.capture.ser import SerReader, unix_from_ticks
from backend.capture.video import _BAYER_TO_COLOR_ID
from backend.modes.live_stack.controller import (POSE_EXTS, _replay_bayer_info, dng_info,
                                                 pose_files, read_pose)
from backend.processing.timestamp import draw_timestamp
from backend.modes.jsk_live.engine import JSKLiveProcessor

log = logging.getLogger(__name__)

# Motif Bayer → conversion OpenCV vers RGB (OpenCV nomme le motif décalé d'un pixel)
_BAYER_CV = {"RGGB": cv2.COLOR_BayerBG2RGB, "BGGR": cv2.COLOR_BayerRG2RGB,
             "GRBG": cv2.COLOR_BayerGB2RGB, "GBRG": cv2.COLOR_BayerGR2RGB}
_COLOR_TO_BAYER = {v: k for k, v in _BAYER_TO_COLOR_ID.items()}


def _pose_time(f: Path) -> float | None:
    """Heure de prise d'une pose (s Unix) pour l'incrustation : DATE-OBS (ou
    DATE) du FITS en UTC ; DateTimeOriginal du DNG (heure locale). None si
    absente ou antérieure à 2000 : pas d'incrustation plutôt qu'une heure fausse."""
    from datetime import datetime, timezone
    try:
        if f.suffix.lower() == ".dng":
            import tifffile
            with tifffile.TiffFile(f) as t:
                exif = t.pages[0].tags.get("ExifTag")
                txt = (exif.value.get("DateTimeOriginal") if exif else None) or \
                    getattr(t.pages[0].tags.get("DateTime"), "value", None)
            t = datetime.strptime(txt.strip("\0 "), "%Y:%m:%d %H:%M:%S").timestamp() if txt else None
            return t if t and t > 946684800 else None
        from astropy.io import fits as _fits
        h = _fits.getheader(f)
        txt = h.get("DATE-OBS") or h.get("DATE")
        if not txt:
            return None
        d = datetime.fromisoformat(str(txt).strip())
        t = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        # Horloge non réglée à la prise (ex. INDI pylibcamera : 1970) : pas d'heure
        return t if t > 946684800 else None
    except Exception:
        return None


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
        self.sky_mp4 = False                      # ciel (constellations…) incrusté dans le MP4
        self._sky = None                          # SkyOverlay de la résolution courante
        self._sky_layer = None                    # calque du ciel mis en cache (voir _apply_sky)
        self._sky_collect = None                  # images RAW recueillies pour « Résoudre » en direct
        self._sky_rendering = False               # calque du ciel en cours de tracé (fil à part)

    def configure(self, **kwargs) -> None:
        p = self.processor
        p.configure(**kwargs)
        if kwargs.get("timestamp") is not None:
            self.timestamp = bool(kwargs["timestamp"])
        if any(k in kwargs for k in ("color_enabled", "r_gain", "g_gain", "b_gain", "contrast")):
            p.set_color(**{k: kwargs[k] for k in ("color_enabled", "r_gain", "g_gain", "b_gain", "contrast")
                           if k in kwargs and kwargs[k] is not None})
        if kwargs.get("sky_mp4") is not None:
            self.sky_mp4 = bool(kwargs["sky_mp4"])

    # ── Ciel : plate solving de l'empilement, tracé dans le MP4 ──────────
    SKY_FRAMES_S = 2.0    # pose totale recueillie pour « Résoudre » en direct
    SKY_FRAMES_MAX = 10

    def _collect_sky(self, arr: np.ndarray, meta) -> None:
        """Boucle live : ajoute l'image RAW à la collecte de « Résoudre »."""
        c = self._sky_collect
        if c is None or c["done"].is_set():
            return
        a = arr.astype(np.float32)
        c["acc"] = a if c["acc"] is None else c["acc"] + a
        c["k"] += 1
        if c["k"] >= c["n"]:
            c["done"].set()

    def _live_raw_for_sky(self) -> tuple[np.ndarray | None, int]:
        """En direct : moyenne de ~2 s d'images RAW prises dans le flux JSK
        (10 au plus), indépendante des réglages d'empilement (une fenêtre
        d'une image de 0,2 s est trop bruitée pour un champ de 150°)."""
        m = self._last_meta
        exp_s = max(1e-4, getattr(m, "exposure_us", 100_000) / 1e6)
        n = max(1, min(self.SKY_FRAMES_MAX, int(np.ceil(self.SKY_FRAMES_S / exp_s))))
        c = {"n": n, "k": 0, "acc": None, "done": threading.Event()}
        self._sky_collect = c
        try:
            c["done"].wait(timeout=n * exp_s * 3 + 10)
        finally:
            self._sky_collect = None
        return (None, 0) if c["acc"] is None else (c["acc"] / c["k"], c["k"])

    def solve_sky(self, wide: bool = True) -> dict | None:
        """Résout le ciel de JSK → étalonnage (voir astrometry/skycal), ou None.
        En direct : ~2 s d'images RAW recueillies dans le flux ; sinon (rejeu
        terminé, arrêt) : l'image RAW empilée affichée. Bayer pleine résolution
        réduit 2×2 (somme des 4 couleurs) puis médiane 3×3 (pixels chauds)."""
        from backend.astrometry import skycal
        raw, n_used = self._live_raw_for_sky() if self.mode == "live" else (None, 0)
        if raw is None:
            raw, n_used = self.processor.current_raw_mean(), self.processor.stack_count
        if raw is None:
            raise RuntimeError("aucune image : lancer l'aperçu")
        h, w = raw.shape
        cal = skycal.solve_gray(skycal.raw_gray(raw), time.time(), (w, h), wide=wide)
        if cal:
            cal["averaged"] = n_used
        return cal

    def set_sky(self, cal: dict | None) -> None:
        """Résolution partagée (JSK ou Capture : même caméra fixe)."""
        from backend.astrometry import skycal
        self._sky = skycal.SkyOverlay(cal) if cal else None
        self._sky_layer = None

    SKY_LAYER_S = 10.0   # ciel : ~0,04° en 10 s, moins d'un pixel au 2,8 mm

    def _render_sky_layer(self, sky, size: tuple[int, int], unix_s: float) -> None:
        """Fil à part : calque tracé deux fois, sur fond noir et sur fond blanc,
        d'où la transparence de chaque pixel (bords lissés des lignes et des
        textes) : α = 1 − (blanc − noir)/255, couleur prémultipliée = noir.
        Réduit à ses pixels (indices, α, couleur). Mesuré en 3856×2180 :
        ~0,3-0,4 s par tracé — hors de la boucle JSK, qui garde l'ancien calque.
        (Un seul tracé sur fond sombre recopié tel quel donnait un liseré noir.)"""
        try:
            w, h = size
            black = np.zeros((h, w, 3), np.uint8)
            white = np.full((h, w, 3), 255, np.uint8)
            sky.draw(black, unix_s)
            sky.draw(white, unix_s)
            fb, fw = black.reshape(-1, 3), white.reshape(-1, 3)
            idx = np.flatnonzero((fb != 0).any(axis=1) | (fw != 255).any(axis=1))
            b, wt = fb[idx].astype(np.float32), fw[idx].astype(np.float32)
            alpha = np.clip(1.0 - (wt - b).max(axis=1, keepdims=True) / 255.0, 0.0, 1.0)
            self._sky_layer = (sky, size, unix_s, idx, (1.0 - alpha), b)
        except Exception:
            log.exception("Calque du ciel JSK")
        finally:
            self._sky_rendering = False

    def _apply_sky(self, bgr: np.ndarray, unix_s: float) -> None:
        """Incruste le ciel : seuls les pixels du calque sont mélangés (quelques
        ms en 3856×2180, mesurées ci-dessous ; budget JSK < 150 ms/image). Le
        calque est refait toutes les 10 s dans un fil à part ; la toute
        première image après « Résoudre » peut sortir sans ciel."""
        sky = self._sky
        h, w = bgr.shape[:2]
        if sky is None or tuple(sky.cal["image_size"]) != (w, h):
            return   # autre taille d'image (SER d'un autre mode) : pas de tracé faux
        lay = self._sky_layer
        fresh = lay is not None and lay[0] is sky and lay[1] == (w, h)
        if (not fresh or abs(unix_s - lay[2]) > self.SKY_LAYER_S) and not self._sky_rendering:
            self._sky_rendering = True
            threading.Thread(target=self._render_sky_layer, args=(sky, (w, h), unix_s),
                             daemon=True, name="jsk-sky-layer").start()
        if fresh:   # mélange : image × (1 − α) + couleur prémultipliée
            flat = bgr.reshape(-1, 3)
            idx, keep, prem = lay[3], lay[4], lay[5]
            flat[idx] = np.clip(flat[idx] * keep + prem + 0.5, 0, 255).astype(np.uint8)

    def _open_writer(self, w: int, h: int, fps: float) -> None:
        """MP4 H.264 encodé dans un fil à part (capture/mp4_writer.py). La
        vidéo ne perd jamais une image traitée : si l'encodeur prend du retard,
        la boucle l'attend, et c'est l'APERÇU qui saute des images (jpeg())."""
        from backend.capture.mp4_writer import ThreadedMp4Writer
        self.out_path = self.storage.video_path("mp4")
        self.progress["dropped"] = 0
        try:
            self._writer = ThreadedMp4Writer(str(self.out_path), w, h, fps, crf=18, drop=False,
                                             on_timing=lambda ms: self._smooth("enc_ms", ms))
        except Exception:
            self._writer = None
            log.exception("MP4 JSK non ouvert (%s)", self.out_path)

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
        self.processor.bayer_pattern = _BAYER_CV["RGGB"]   # IMX585 (un rejeu a pu le changer)
        self._src_bits = camera.raw_bits
        self.mode = "live"
        self._fps = fps
        self._thread = threading.Thread(target=self._live_loop, args=(camera,),
                                        daemon=True, name="jsk-live")
        self._thread.start()

    def _live_loop(self, camera) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            t_loop = time.perf_counter()
            while not stop.is_set():
                t_cap = time.perf_counter()
                arr, meta = camera.capture_raw_array()
                self._last_meta = meta
                t0 = time.perf_counter()
                self._collect_sky(arr, meta)
                self.processor.add_raw_frame(arr)
                self.progress["frames"] += 1
                rgb = self.processor.process_current()
                self._timing(t0)
                t_out = time.perf_counter()
                if rgb is not None:
                    if self.recording and self._writer is None:
                        self._open_writer(rgb.shape[1], rgb.shape[0], self._fps)
                    elif not self.recording and self._writer is not None:
                        self._close_writer()   # MP4 finalisé, l'aperçu continue
                    self._emit(rgb, meta.wall_time)
                t_end = time.perf_counter()
                # Où passe le temps d'une image (lissé) : attente de l'image
                # RAW (capteur + copie), traitement (ms), écriture MP4, cadence
                self._smooth("cap_ms", (t0 - t_cap) * 1000)
                self._smooth("out_ms", (t_end - t_out) * 1000)
                self._smooth("period_ms", (t_end - t_loop) * 1000)
                t_loop = t_end
        except Exception:
            log.exception("Boucle JSK interrompue")
        finally:
            self._close_writer()
            if self._thread is threading.current_thread():
                self.mode = None

    # ── Rejeu/rendu SER ou série de poses FITS/DNG → MP4 traité ──────────
    def start_replay(self, path: str, fps: float = 25.0) -> None:
        if self.mode:
            raise RuntimeError("JSK déjà actif")
        src = Path(path)
        if src.is_file() and src.suffix.lower() in POSE_EXTS:
            src = src.parent   # une pose choisie : toute sa série est rendue
        self._reset()
        self.recording = True
        self.mode = "replay"
        self._fps = fps
        target = self._replay_loop if src.suffix.lower() == ".ser" else self._replay_poses
        self._thread = threading.Thread(target=target, args=(str(src),),
                                        daemon=True, name="jsk-replay")
        self._thread.start()

    def _replay_loop(self, ser_path: str) -> None:
        stop = self._stop   # signal propre à CETTE exécution (voir _reset)
        try:
            with SerReader(ser_path) as r:
                self.processor.bayer_pattern = _BAYER_CV.get(
                    _COLOR_TO_BAYER.get(r.header.color_id, "RGGB"), _BAYER_CV["RGGB"])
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

    def _replay_poses(self, folder: str) -> None:
        """Série de poses FITS ou DNG (ordre naturel des noms) rendue comme un
        SER. read_pose() livre le DNG déjà justifié MSB ; le FITS (vraies
        valeurs, BITDEPTH) est monté sur l'échelle 16 bits. Poses illisibles
        ou de taille différente : sautées, pas fatales."""
        stop = self._stop
        try:
            files = pose_files(Path(folder))
            self.progress["total"] = len(files)
            if not files:
                return
            pattern, black16, shift = _replay_bayer_info(Path(folder))
            self.processor.bayer_pattern = _BAYER_CV.get(pattern, _BAYER_CV["RGGB"])
            if files[0].suffix.lower() == ".dng":
                self._src_bits = 16 - dng_info(files[0])[1]
            else:
                self._src_bits = 16 - shift
            shape = None
            for i, f in enumerate(files):
                if stop.is_set():
                    break
                try:
                    data = read_pose(f)
                except Exception as exc:
                    log.warning("Rendu JSK : pose illisible sautée %s (%s)", f.name, exc)
                    self.progress["unreadable"] = self.progress.get("unreadable", 0) + 1
                    continue
                if data.ndim != 2 or (shape is not None and data.shape != shape):
                    log.warning("Rendu JSK : pose non RAW ou de taille différente sautée %s", f.name)
                    self.progress["unreadable"] = self.progress.get("unreadable", 0) + 1
                    continue
                f16 = data.astype(np.uint16)
                if shift:
                    f16 <<= shift
                if shape is None:
                    shape = data.shape
                    # Noir de l'en-tête, sinon estimé comme pour un SER
                    self.processor.black = black16 or min(3200.0, float(np.percentile(f16, 0.5)))
                t0 = time.perf_counter()
                self.processor.add_raw_frame(f16)
                self.progress["frames"] = i + 1
                rgb = self.processor.process_current()
                self._timing(t0)
                if rgb is not None:
                    if self._writer is None:
                        self._open_writer(rgb.shape[1], rgb.shape[0], self._fps)
                    self._emit(rgb, _pose_time(f))
        except Exception:
            log.exception("Rendu JSK de poses interrompu")
        finally:
            self._close_writer()
            if self._thread is threading.current_thread():
                self.mode = None

    def _timing(self, t0: float) -> None:
        """Temps de traitement par image (accumulation → RGB), lissé."""
        self._smooth("ms", (time.perf_counter() - t0) * 1000)

    def _smooth(self, key: str, ms: float) -> None:
        prev = self.progress.get(key)
        self.progress[key] = round(ms if prev is None else 0.9 * prev + 0.1 * ms, 1)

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
            if self.sky_mp4 and unix_s:
                self._apply_sky(bgr, unix_s)
            if self.timestamp and unix_s:
                draw_timestamp(bgr, unix_s)
            t_w = time.perf_counter()
            if self._writer.write(bgr):   # encodage dans le fil du MP4 (enc_ms) ; attend si file pleine
                self.progress["written"] += 1
            else:
                self.progress["dropped"] = self.progress.get("dropped", 0) + 1
            self._smooth("wait_ms", (time.perf_counter() - t_w) * 1000)   # attente de l'encodeur

    def jpeg(self) -> bytes | None:
        """JPEG de la dernière image traitée, encodé une fois par image.
        Pendant un enregistrement, l'aperçu cède la place à la vidéo : si
        l'encodeur MP4 a du travail en attente, on renvoie l'image d'aperçu
        précédente (image d'aperçu sautée) ; en mode natif (≥ 3000 px), il est
        encodé en demi-taille (~25 ms au lieu de ~90 ms). Binning et crops
        gardent l'aperçu en pleine résolution (JPEG déjà bon marché)."""
        rgb = self.last_rgb
        if rgb is None:
            return None
        wr = self._writer
        with self._lock:
            if wr is not None and wr.busy and self.last_jpeg is not None:
                return self.last_jpeg
            if self._jpeg_for is not rgb:
                img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                if wr is not None and img.shape[1] >= 3000:
                    img = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
                ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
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
            from backend.astrometry.fits_wcs import solve_cards
            # Bayer pleine résolution : la réduction 2×2 de solve_cards en fait la somme
            cards = solve_cards(raw, bayer=True)
            path.write_bytes(write_fits(true_values(raw, bits), meta, cards=cards,
                                        black_level=round(self.processor.black) >> (16 - bits)))
            out["fits"] = str(path.relative_to(self.storage.base))
        return out

    def status(self) -> dict:
        p = self.processor
        rgb = self.last_rgb
        sky = self._sky
        if not self.sky_mp4:
            sky_state = "off"
        elif sky is None:
            sky_state = "unsolved"            # coché, mais aucune résolution
        elif rgb is not None and tuple(sky.cal["image_size"]) != (rgb.shape[1], rgb.shape[0]):
            sky_state = "size"                # résolu dans un autre mode capteur
        else:
            sky_state = "on"
        return {"mode": self.mode, "active": self.mode is not None, "recording": self.recording,
                "sky_mp4": sky_state,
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

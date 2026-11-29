"""Écriture MP4 H.264 dans un fil à part (JSK).

Mesuré sur Pi 5 en 3856×2180 (2026-11-29) : l'ancien cv2.VideoWriter « mp4v »
prenait 253 ms par image sur un seul cœur, dans la boucle JSK — au-delà d'une
pose de 230 ms, la boucle ratait une image du capteur sur deux (4,35 → 2,66
i/s). libx264 « ultrafast » sur 4 cœurs : ~110 ms par image ; en CRF 18, qualité
au moins égale au mp4v (PSNR 37,7 → ~38 dB, étoiles mieux rendues) pour une
taille voisine. Le Pi 5 n'a pas d'encodeur H.264 matériel.

Le fil d'encodage reçoit les images par une file courte (3 images : absorbe
un à-coup). drop=False (par défaut, choix de l'utilisateur : la vidéo ne perd
jamais une image traitée) : file pleine → l'appelant attend. drop=True : image
sautée (comptée dans `dropped`). `busy` : du travail en attente — JSK s'en sert
pour sauter une image d'APERÇU plutôt qu'une image de la vidéo.

Cadence déclarée fixe (`fps`, 25 par défaut) : la vidéo JSK se lit en
accéléré, comme avant (choix de l'utilisateur).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from fractions import Fraction

import cv2
import numpy as np

log = logging.getLogger(__name__)

_STOP = object()


class ThreadedMp4Writer:
    def __init__(self, path: str, width: int, height: int, fps: float = 25.0,
                 crf: int = 18, preset: str = "ultrafast", threads: int = 4,
                 drop: bool = False, on_timing=None) -> None:
        import av

        # yuv420p : dimensions paires obligatoires
        self.w, self.h = width - width % 2, height - height % 2
        self.drop = drop
        self.written = 0
        self.dropped = 0
        self.error: str | None = None
        self._on_timing = on_timing           # callback(ms) : temps d'encodage d'une image
        self._out = av.open(str(path), "w")
        self._st = self._out.add_stream("libx264", rate=Fraction(max(1.0, fps)).limit_denominator(1000))
        self._st.width, self._st.height, self._st.pix_fmt = self.w, self.h, "yuv420p"
        self._st.options = {"preset": preset, "crf": str(int(crf))}
        self._st.thread_count = threads
        self._q: queue.Queue = queue.Queue(maxsize=3)
        self._thread = threading.Thread(target=self._run, daemon=True, name="mp4-encode")
        self._thread.start()

    def isOpened(self) -> bool:            # même interface que cv2.VideoWriter
        return self.error is None

    @property
    def busy(self) -> bool:
        """Images en attente d'encodage."""
        return self._q.qsize() > 0

    def write(self, bgr: np.ndarray) -> bool:
        """Confie une image BGR uint8 (h, w, 3) à l'encodeur ; l'appelant ne
        doit plus la modifier. Renvoie False si elle a été sautée."""
        if self.error is not None:
            return False
        try:
            self._q.put(bgr, block=not self.drop)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _run(self) -> None:
        import av

        while True:
            img = self._q.get()
            if img is _STOP:
                break
            if self.error is not None:
                continue
            try:
                t0 = time.perf_counter()
                if img.shape[0] != self.h or img.shape[1] != self.w:
                    img = img[: self.h, : self.w]
                yuv = cv2.cvtColor(np.ascontiguousarray(img), cv2.COLOR_BGR2YUV_I420)
                for pk in self._st.encode(av.VideoFrame.from_ndarray(yuv, format="yuv420p")):
                    self._out.mux(pk)
                self.written += 1
                if self._on_timing is not None:
                    self._on_timing((time.perf_counter() - t0) * 1000)
            except Exception as e:
                self.error = str(e)
                log.exception("Encodage MP4")

    def release(self) -> None:
        """Encode les images en attente, termine et ferme le fichier."""
        self._q.put(_STOP)
        self._thread.join()
        try:
            for pk in self._st.encode():
                self._out.mux(pk)
        except Exception:
            log.exception("Fin d'encodage MP4")
        finally:
            self._out.close()

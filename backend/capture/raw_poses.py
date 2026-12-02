"""Enregistrement des poses brutes d'un empilement caméra (Live Stack, Galaxy).

Chaque image RAW reçue de la caméra est écrite en FITS Bayer (même format
que la photo FITS de Capture : vraies valeurs ADC, BAYERPAT, BITDEPTH,
BLKLEVEL), AVANT toute fusion ou traitement, qu'elle soit ensuite empilée
ou rejetée. Le dossier se rejoue tel quel dans Live Stack ou Galaxy.

Dossier : <base>/poses/<Objet>_<AAAA-MM-JJ_HHhMM>/<Objet>_0001.fits
(sans nom d'objet : <mode>_<date>). L'écriture (~17 Mo par pose en pleine
résolution) se fait dans un fil à part, pour ne pas retarder l'empilement ;
la file est bornée : si le support suit mal, c'est la capture qui attend,
aucune pose n'est perdue. Sous MIN_FREE_BYTES d'espace libre,
l'enregistrement s'arrête (l'empilement continue).
"""
from __future__ import annotations

import logging
import queue
import re
import shutil
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from backend.capture.fits_writer import fits_black_level, true_values, write_fits

log = logging.getLogger(__name__)

MIN_FREE_BYTES = 2_000_000_000


_LIGATURES = str.maketrans({"Œ": "OE", "œ": "oe", "Æ": "AE", "æ": "ae", "ß": "ss"})


def safe_name(text: str) -> str:
    """Nom d'objet → morceau de nom de fichier (ASCII, sans espace) ;
    « M 31 » → « M31 », « Œil de chat » → « OEil_de_chat »."""
    t = unicodedata.normalize("NFKD", (text or "").translate(_LIGATURES)).encode("ascii", "ignore").decode()
    t = re.sub(r"(?<=[A-Za-z]) +(?=\d)", "", t.strip())
    t = re.sub(r"[^A-Za-z0-9+\-]+", "_", t).strip("_")
    return t[:40]


def _fits_str(text: str) -> str:
    """Valeur chaîne FITS : ASCII imprimable, apostrophes doublées."""
    t = unicodedata.normalize("NFKD", text.translate(_LIGATURES)).encode("ascii", "ignore").decode()
    t = "".join(c for c in t if 32 <= ord(c) < 127).replace("'", "''")
    return t[:60]


class RawPoseRecorder:
    def __init__(self, base: Path, mode: str, object_name: str = "", profile=None) -> None:
        self.object_name = (object_name or "").strip()
        stem = safe_name(self.object_name) or mode
        started = datetime.now()
        d = Path(base) / "poses" / f"{stem}_{started.strftime('%Y-%m-%d_%Hh%M')}"
        n = 2
        while d.exists():   # deux séquences dans la même minute
            d = d.with_name(f"{stem}_{started.strftime('%Y-%m-%d_%Hh%M')}_{n}")
            n += 1
        d.mkdir(parents=True)
        self.dir, self.stem, self.profile = d, stem, profile
        self.saved = 0
        self.error: str | None = None
        self._q: queue.Queue = queue.Queue(maxsize=3)
        self._thread = threading.Thread(target=self._run, daemon=True, name="raw-poses")
        self._thread.start()

    def add(self, arr: np.ndarray, meta) -> None:
        """Pose RAW (uint16 justifié MSB) + métadonnées caméra. Copiée : le
        tampon de la caméra peut être réutilisé."""
        if self.error is None:
            # début de pose ≈ réception − durée de pose
            t = datetime.now(timezone.utc) - timedelta(microseconds=getattr(meta, "exposure_us", 0) or 0)
            self._q.put((arr.copy(), meta, t))

    def close(self) -> None:
        """Termine les écritures en attente."""
        self._q.put(None)
        self._thread.join(timeout=30.0)
        if self.saved == 0:
            try:
                self.dir.rmdir()   # aucune pose : pas de dossier vide laissé
            except OSError:
                pass

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            if self.error is not None:
                continue
            arr, meta, t = item
            try:
                if self.saved % 10 == 0 and shutil.disk_usage(self.dir).free < MIN_FREE_BYTES:
                    raise OSError("espace disque insuffisant (< 2 Go libres)")
                cards = [f"DATE-OBS= '{t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:23]}' / UTC, start of exposure"]
                if self.object_name:
                    cards.insert(0, f"OBJECT  = '{_fits_str(self.object_name):<8}'")
                data = write_fits(true_values(arr, meta.bits), meta,
                                  black_level=fits_black_level(meta, self.profile), cards=cards)
                path = self.dir / f"{self.stem}_{self.saved + 1:04d}.fits"
                path.write_bytes(data)
                self.saved += 1
            except Exception as exc:
                self.error = str(exc)
                log.error("Poses brutes : enregistrement arrêté (%s)", exc)

    def status(self, base: Path) -> dict:
        return {"dir": str(self.dir.relative_to(base)), "saved": self.saved, "error": self.error}

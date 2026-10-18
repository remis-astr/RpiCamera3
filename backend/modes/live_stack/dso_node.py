"""Moteur Live Stack « Multicam DSO » : le pipeline ciel profond de Multicam
(web/multicam/dso_stacker.js) exécuté sous Node sur le Pi 5.

Pourquoi : comparé sur 30 poses réelles de M81 (IMX585), ce pipeline donne un
stack nettement meilleur que le moteur Python d'origine — pixels chauds et
bruit de ligne corrigés sur le RAW (plus de traînées colorées), tri et
pondération sur la forme des étoiles, drizzle Bayer, rejet σ au fil de l'eau,
étoiles plus fines (FWHM 4,5 contre 5,0 px). Le faire tourner tel quel plutôt
que le porter : même résultat que les pages Multicam du mode « navigateur »,
et ses évolutions arrivent par tools/sync_multicam_web.sh. Coût mesuré :
~1,3 s par pose 1920×1080 sur un cœur du Pi 5 (chemin CPU).

Même interface que LiveStackEngine (add_frame → LiveStackState, reset,
accepted/rejected) : le contrôleur Live Stack choisit l'un ou l'autre.
Entrée : RAW Bayer uint16 justifié MSB (capteur) — les sources à vraies
valeurs (SER/FITS) passent `input_shift` = 16 - profondeur.
"""
from __future__ import annotations

import json
import logging
import struct
import subprocess
import threading
from pathlib import Path

import numpy as np

from backend.modes.live_stack.engine import LiveStackState

log = logging.getLogger(__name__)

WORKER = Path(__file__).with_name("dso_worker.mjs")
SNAPSHOT_EVERY = 2   # snapshot (débayérisage du drizzle, ~0,3 s) une pose sur N


class DsoNodeEngine:
    def __init__(self, bayer: str = "RGGB", black16: float = 0.0, input_shift: int = 0,
                 opts: dict | None = None):
        self.bayer = bayer
        self.black16 = float(black16)     # niveau de noir, échelle 16 bits
        self.input_shift = int(input_shift)
        self.opts = opts or {}
        self._proc: subprocess.Popen | None = None
        self._size: tuple[int, int] | None = None
        self._lock = threading.Lock()
        self._stack: np.ndarray | None = None
        self.accepted = 0
        self.rejected = 0
        self.last_report: dict | None = None

    # ── Processus Node ───────────────────────────────────────────────────
    def _start(self, w: int, h: int) -> None:
        self._proc = subprocess.Popen(["node", str(WORKER)], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._pump_stderr, args=(self._proc,), daemon=True,
                         name="dso-node-log").start()
        meta, _ = self._call({"cmd": "init", "width": w, "height": h, "bayer": self.bayer,
                              "opts": self.opts})
        self._size = (w, h)
        log.info("Moteur Multicam DSO démarré (%dx%d, %s)", w, h, meta.get("backend"))

    @staticmethod
    def _pump_stderr(proc) -> None:
        for line in proc.stderr:
            log.info("[dso] %s", line.decode(errors="replace").rstrip())

    def _call(self, meta: dict, payload: bytes = b"") -> tuple[dict, bytes]:
        j = json.dumps({**meta, "bytes": len(payload)}).encode()
        self._proc.stdin.write(struct.pack(">I", len(j)) + j + payload)
        self._proc.stdin.flush()
        head = self._read(4)
        resp = json.loads(self._read(struct.unpack(">I", head)[0]))
        data = self._read(resp["bytes"]) if resp.get("bytes") else b""
        if not resp.get("ok"):
            raise RuntimeError(f"moteur Multicam DSO : {resp.get('error')}")
        return resp, data

    def _read(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self._proc.stdout.read(n - len(buf))
            if not chunk:
                raise RuntimeError("moteur Multicam DSO : processus Node arrêté")
            buf += chunk
        return buf

    # ── Interface LiveStackEngine ────────────────────────────────────────
    def add_frame(self, raw_u16: np.ndarray, r_gain: float = 1.0, b_gain: float = 1.0) -> LiveStackState:
        h, w = raw_u16.shape
        with self._lock:
            if self._proc is None:
                self._start(w, h)
            elif self._size != (w, h):
                raise RuntimeError(f"taille changée ({self._size} → {w}x{h}) : relancer le Live Stack")
            data = raw_u16.astype(np.uint16, copy=False)
            if self.input_shift:
                data = (data.astype(np.uint32) << self.input_shift).clip(0, 65535).astype(np.uint16)
            resp, _ = self._call({"cmd": "frame", "black": self.black16 / 65535.0},
                                 np.ascontiguousarray(data, dtype="<u2").tobytes())
            rep = resp["report"]
            self.last_report = rep
            ok = bool(rep.get("accepted"))
            self.accepted += ok
            self.rejected += not ok
            if ok and (self.accepted <= 1 or self.accepted % SNAPSHOT_EVERY == 0):
                snap, raw = self._call({"cmd": "snapshot"})
                rgba = np.frombuffer(raw, dtype=np.float32).reshape(snap["height"], snap["width"], 4)
                rgb = rgba[:, :, :3] * np.float32(65535.0)
                rgb[:, :, 0] *= r_gain
                rgb[:, :, 2] *= b_gain
                self._stack = rgb
        params = {k: rep.get(k) for k in ("stars", "matched", "hfr", "weight", "hotPixels", "reason")
                  if rep.get(k) is not None}
        return LiveStackState(stack_rgb=self._stack, num_stacked=self.accepted,
                              last_accepted=ok, last_params=params)

    def add_rgb(self, rgb: np.ndarray) -> LiveStackState:
        raise RuntimeError("moteur Multicam DSO : entrée RAW Bayer seulement (pas de SER couleur)")

    def reset(self) -> None:
        with self._lock:
            self.close()
            self._stack = None
            self.accepted = self.rejected = 0
            self.last_report = None

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.kill()
            self._proc = None
            self._size = None

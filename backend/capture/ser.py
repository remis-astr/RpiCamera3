"""Lecture/écriture SER (format FireCapture/SharpCap/PIPP, spec "LUCAM-RECORDER").

Porté depuis RPiCamera2.py (create_ser_header/convert_raw_to_ser et le lecteur
de fichiers ~L1540). Différence volontaire par rapport à l'ancien code : le
lecteur ne débayérise JAMAIS une frame Bayer — il renvoie le Bayer brut
uint16/uint8 tel quel, pour rester compatible avec le pipeline Lucky Stack
RAW (score + alignement sur G1, débayérisation unique en fin de stack).
Le débayérisage immédiat de l'ancien code visait le pipeline RGB8, pas le RAW.

Usage prévu : rejouer des SER Bayer déjà capturés (ex. vidéos Jupiter) dans
le pipeline Lucky Stack RAW pour comparer des algorithmes d'alignement sans
attendre une nuit claire.
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np

HEADER_SIZE = 178
SIGNATURE = b"LUCAM-RECORDER"

# ColorID SER : 0=MONO, 8=BAYER_RGGB, 9=BAYER_GRBG, 10=BAYER_GBRG, 11=BAYER_BGGR,
# 100=RGB, 101=BGR. Note la convention OpenCV décalée vs ces libellés SER
# (BAYER_RGGB=8 correspond à cv2.COLOR_BayerBG2RGB, pas BayerRG) — même
# mapping que FireCapture/SharpCap/PIPP, vérifié empiriquement dans Rpicamera2.
COLOR_MONO = 0
BAYER_RGGB = 8
BAYER_GRBG = 9
BAYER_GBRG = 10
BAYER_BGGR = 11
COLOR_RGB = 100
COLOR_BGR = 101

BAYER_COLOR_IDS = {BAYER_RGGB, BAYER_GRBG, BAYER_GBRG, BAYER_BGGR}

_BAYER_LABEL = {
    BAYER_RGGB: "RGGB",
    BAYER_GRBG: "GRBG",
    BAYER_GBRG: "GBRG",
    BAYER_BGGR: "BGGR",
}


@dataclass
class SerHeader:
    color_id: int
    little_endian: bool
    width: int
    height: int
    bit_depth: int
    frame_count: int

    @property
    def is_bayer(self) -> bool:
        return self.color_id in BAYER_COLOR_IDS

    @property
    def channels(self) -> int:
        return 3 if self.color_id in (COLOR_RGB, COLOR_BGR) else 1

    @property
    def bayer_pattern(self) -> str | None:
        return _BAYER_LABEL.get(self.color_id)

    @property
    def bytes_per_pixel(self) -> int:
        return (self.bit_depth + 7) // 8

    @property
    def frame_bytes(self) -> int:
        return self.width * self.height * self.bytes_per_pixel * self.channels


def read_ser_header(f: BinaryIO) -> SerHeader:
    raw = f.read(HEADER_SIZE)
    if len(raw) < HEADER_SIZE:
        raise ValueError("fichier SER tronqué (en-tête incomplet)")
    if raw[:14] != SIGNATURE:
        raise ValueError(f"signature SER invalide: {raw[:14]!r}")
    color_id, endian, width, height, bit_depth, frame_count = struct.unpack_from(
        "<iiiiii", raw, 18
    )
    return SerHeader(
        color_id=color_id,
        little_endian=(endian == 0),
        width=width,
        height=height,
        bit_depth=bit_depth,
        frame_count=frame_count,
    )


class SerReader:
    """Itère les frames d'un SER. `frame(i)` renvoie le tableau natif
    (Bayer brut si `header.is_bayer`, RGB/BGR si couleur, mono sinon) —
    jamais débayérisé ici."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._f = open(self.path, "rb")
        self.header = read_ser_header(self._f)

    @property
    def n_frames(self) -> int:
        return self.header.frame_count

    def frame(self, index: int) -> np.ndarray:
        h = self.header
        if not (0 <= index < h.frame_count):
            raise IndexError(f"frame {index} hors limites (0..{h.frame_count - 1})")
        self._f.seek(HEADER_SIZE + index * h.frame_bytes)
        raw = self._f.read(h.frame_bytes)
        if len(raw) < h.frame_bytes:
            raise EOFError(f"frame {index} tronquée")
        dtype = np.uint8 if h.bytes_per_pixel == 1 else (
            np.dtype("<u2") if h.little_endian else np.dtype(">u2")
        )
        arr = np.frombuffer(raw, dtype=dtype)
        if h.bytes_per_pixel > 1 and not h.little_endian:
            arr = arr.astype("<u2")  # normalise en little-endian natif
        if h.channels == 3:
            img = arr.reshape(h.height, h.width, 3)
            if h.color_id == COLOR_BGR:
                img = img[:, :, ::-1]
            return img
        return arr.reshape(h.height, h.width)

    def __iter__(self):
        for i in range(self.n_frames):
            yield self.frame(i)

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> "SerReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _build_header_bytes(width: int, height: int, bit_depth: int, color_id: int) -> bytes:
    header = bytearray(HEADER_SIZE)
    header[0:14] = SIGNATURE
    struct.pack_into("<I", header, 14, 0)          # LuID
    struct.pack_into("<I", header, 18, color_id)
    struct.pack_into("<I", header, 22, 0)           # LittleEndian
    struct.pack_into("<I", header, 26, width)
    struct.pack_into("<I", header, 30, height)
    struct.pack_into("<I", header, 34, bit_depth)
    struct.pack_into("<I", header, 38, 0)           # FrameCount, mis à jour à la fermeture
    header[42:42 + len(b"Rpicamera3")] = b"Rpicamera3"
    header[82:82 + len(b"Raspberry Pi Camera")] = b"Raspberry Pi Camera"
    timestamp = int(time.time() * 1_000_000)
    struct.pack_into("<Q", header, 162, timestamp)
    struct.pack_into("<Q", header, 170, timestamp)
    return bytes(header)


class SerWriter:
    """Écrit un SER Bayer ou RGB, timestamps en trailer (SER v3)."""

    def __init__(self, path: str | Path, width: int, height: int,
                 bit_depth: int = 16, color_id: int = BAYER_RGGB) -> None:
        self.path = Path(path)
        self.width = width
        self.height = height
        self.bit_depth = bit_depth
        self.color_id = color_id
        self._frame_count = 0
        self._timestamps: list[int] = []
        self._f = open(self.path, "wb")
        self._f.write(_build_header_bytes(width, height, bit_depth, color_id))

    def add_frame(self, data: np.ndarray) -> None:
        dtype = np.uint8 if self.bit_depth <= 8 else np.dtype("<u2")
        self._f.write(np.ascontiguousarray(data, dtype=dtype).tobytes())
        self._timestamps.append(int(time.time() * 1_000_000))
        self._frame_count += 1

    def close(self) -> None:
        for ts in self._timestamps:
            self._f.write(struct.pack("<Q", ts))
        self._f.close()
        with open(self.path, "r+b") as f:
            f.seek(38)
            f.write(struct.pack("<I", self._frame_count))

    def __enter__(self) -> "SerWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

"""Écriture FITS minimale pour une frame RAW Bayer uint16.

Repris de Multicam (format déjà éprouvé : lisible par Siril/PixInsight,
BAYERPAT correct pour le débayérisation en aval, BLKLEVEL/BITDEPTH pour que
Live Stack puisse normaliser correctement). Seule différence : pas besoin
du dépaquetage bit-à-bit, `data` arrive déjà en uint16 (voir
CameraController.capture_raw_array).
"""
from __future__ import annotations

import numpy as np


def fits_black_level(meta, profile=None) -> int | None:
    black16 = profile.black_level if profile is not None else 0
    if not black16:
        return None
    return round(black16 / 2 ** (16 - meta.bits))


def write_fits(data: np.ndarray, meta, black_level: int | None = None) -> bytes:
    height, width = data.shape
    exp_s = meta.exposure_us / 1e6
    cards = [
        "SIMPLE  =                    T",
        "BITPIX  =                   16",
        "NAXIS   =                    2",
        f"NAXIS1  = {width:>20d}",
        f"NAXIS2  = {height:>20d}",
        "BSCALE  =                  1.0",
        "BZERO   =              32768.0",
        f"BAYERPAT= '{meta.bayer:<8}'",
        "XBAYROFF=                    0",
        "YBAYROFF=                    0",
        f"EXPTIME = {exp_s:>20.6f}",
        f"GAIN    = {meta.gain:>20.4f}",
        f"INSTRUME= '{meta.sensor.upper():<8}'",
        f"BITDEPTH= {meta.bits:>20d} / sensor ADC bits, data not shifted",
        *([f"BLKLEVEL= {black_level:>20d} / [ADU] black level, data units"] if black_level is not None else []),
        "END     ",
    ]
    hdr = b"".join(c.ljust(80).encode("ascii") for c in cards)
    hdr += b" " * ((2880 - len(hdr) % 2880) % 2880)
    raw_i16 = (data.astype(np.int32) - 32768).astype(np.int16).astype(">i2").tobytes()
    raw_i16 += b"\x00" * ((2880 - len(raw_i16) % 2880) % 2880)
    return hdr + raw_i16

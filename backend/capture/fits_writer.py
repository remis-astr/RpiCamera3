"""Écriture FITS minimale pour une frame RAW Bayer uint16.

Repris de Multicam (format déjà éprouvé : lisible par Siril/PixInsight,
BAYERPAT correct pour le débayérisation en aval, BLKLEVEL/BITDEPTH pour que
Live Stack puisse normaliser correctement). Seule différence : pas besoin
du dépaquetage bit-à-bit, `data` arrive déjà en uint16 (voir
CameraController.capture_raw_array).
"""
from __future__ import annotations

import numpy as np


def true_values(data: np.ndarray, bits: int) -> np.ndarray:
    """RAW du capteur (justifié MSB, ×2^(16-bits)) → vraies valeurs ADC, la
    convention de nos FITS (BITDEPTH = profondeur des données, BLKLEVEL dans
    les mêmes unités) comme des SER — c'est ce qu'attendent le rejeu Live
    Stack et fits_file_source.js de Multicam, qui décalent de 16 - BITDEPTH."""
    return data >> (16 - bits) if bits < 16 else data


def fits_black_level(meta, profile=None) -> int | None:
    black16 = profile.black_level if profile is not None else 0
    if not black16:
        return None
    return round(black16 / 2 ** (16 - meta.bits))


def write_fits(data: np.ndarray, meta, black_level: int | None = None,
               cards: list[str] | None = None) -> bytes:
    """cards : cartes FITS de 80 caractères en plus (WCS, voir astrometry/fits_wcs)."""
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
        f"GAIN    = {meta.gain:>20.4f} / effective gain (LCG equivalent)",
        *([f"HCG     = {'T' if meta.hcg else 'F':>20} / high conversion gain"]
          if getattr(meta, "hcg", None) is not None else []),
        *([f"EGAIN   = {meta.e_per_unit:>20.6f} / [e-/ADU] data units"]
          if getattr(meta, "e_per_unit", None) else []),
        f"INSTRUME= '{meta.sensor.upper():<8}'",
        f"BITDEPTH= {meta.bits:>20d} / sensor ADC bits, data not shifted",
        *([f"BLKLEVEL= {black_level:>20d} / [ADU] black level, data units"] if black_level is not None else []),
        *(cards or []),
        "END     ",
    ]
    hdr = b"".join(c.ljust(80).encode("ascii") for c in cards)
    hdr += b" " * ((2880 - len(hdr) % 2880) % 2880)
    raw_i16 = (data.astype(np.int32) - 32768).astype(np.int16).astype(">i2").tobytes()
    raw_i16 += b"\x00" * ((2880 - len(raw_i16) % 2880) % 2880)
    return hdr + raw_i16


def write_stack_fits(path, rgb: np.ndarray, full_scale: float = 65535.0,
                     cards: list[str] | None = None, **header) -> None:
    """Écrit un stack RGB linéaire en FITS float32 (3, H, W) normalisé [0,1].

    C'est la sortie « retraitable » des modes de stacking (Siril/PixInsight
    lisent du float32 en [0,1]) — le PNG, lui, n'est que l'aperçu étiré.
    `full_scale` est la valeur d'entrée ramenée à 1.0 ; si le stack la
    dépasse, on normalise par son maximum (toujours linéaire, facteur noté
    dans FULLSCAL). Les `header` en plus deviennent des mots-clés FITS.
    """
    from datetime import datetime, timezone

    from astropy.io import fits as _fits

    data = np.asarray(rgb, dtype=np.float32)
    scale = max(float(full_scale), float(np.nanmax(data)) if data.size else 1.0, 1e-6)
    cube = np.ascontiguousarray(np.transpose(np.clip(data / scale, 0.0, 1.0), (2, 0, 1)))
    hdu = _fits.PrimaryHDU(cube)
    h = hdu.header
    h["FULLSCAL"] = (scale, "valeur d'entree ramenee a 1.0")
    h["DATE"] = (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "UTC creation")
    h["SWCREATE"] = "Rpicamera3"
    for key, val in header.items():
        if val is not None:
            h[key.upper()[:8]] = val
    for c in cards or []:   # WCS (astrometry/fits_wcs) : cartes déjà formées
        h.append(_fits.Card.fromstring(c), end=True)
    hdu.writeto(str(path), overwrite=True)

"""Coordonnées célestes (WCS) dans les FITS empilés : Live, Galaxy, JSK.

À l'enregistrement, l'image empilée (pleine résolution, en niveaux de gris)
est réduite 2×2, débarrassée des pixels chauds et résolue par le service
Skyshot ; l'en-tête reçoit un WCS complet (CTYPE, CRVAL, CRPIX, CD, SIP,
projection fisheye comprise), RA/DEC, OBJCTRA/OBJCTDEC et PLTSOLVD = T —
lisible par astropy, Siril, PixInsight, ASTAP. Sinon PLTSOLVD = F seul.

Le FITS est écrit dans l'ordre des lignes de l'image (première ligne du
tableau = haut de l'image), d'où wcs_cards(..., flip=False).
"""
from __future__ import annotations

import logging
import time

import cv2
import numpy as np

from backend.astrometry import skycal, skyshot

log = logging.getLogger(__name__)

DEADLINE_MS = 15000


def solve_cards(gray: np.ndarray, t: float | None = None, wide: bool = True,
                bayer: bool = False) -> list[str]:
    """Image pleine résolution (h, w) ou (h, w, 3), linéaire ou non (bayer :
    RAW non débayérisé, JSK) → cartes
    FITS de 80 caractères (WCS + centre), ou [PLTSOLVD = F] si non résolue
    ou service absent. Ne lève pas : l'enregistrement passe avant."""
    try:
        g = np.asarray(gray, dtype=np.float32)
        if g.ndim == 3:
            g = g.sum(axis=2)
        h, w = g.shape
        small = skycal.raw_gray(g) if bayer else skycal.reduce_gray(g, hot_pixels=True)
        t0 = time.monotonic()
        cal = skycal.solve_gray(small, time.time() if t is None else t, (w, h),
                                deadline_ms=DEADLINE_MS, wide=wide)
    except skyshot.SolverUnavailable as e:
        log.info("WCS : %s", e)
        return [skyshot._card("PLTSOLVD", False, "plate solving indisponible")]
    except Exception:
        log.exception("WCS : résolution impossible")
        return [skyshot._card("PLTSOLVD", False, "erreur de plate solving")]
    if not cal:
        return [skyshot._card("PLTSOLVD", False, "ciel non resolu")]
    log.info("WCS : résolu en %.1f s, AD %.3f Déc %+.3f, %d étoiles",
             time.monotonic() - t0, cal["ra"], cal["dec"], cal.get("n_matches") or 0)
    return (skyshot.wcs_cards(cal["header"], cal["bin"], h, flip=False)
            + skyshot.center_cards(cal["ra"], cal["dec"], True,
                                   f"Skyshot, {cal.get('n_matches') or 0} etoiles"))

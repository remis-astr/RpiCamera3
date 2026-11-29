"""Test du plate solving Skyshot sur des FITS RAW (Bayer) ou mono.

    .venv/bin/python -m tools.platesolve_test image1.fits [image2.fits …] [--narrow]

Plusieurs fichiers : moyennés avant résolution (une pose courte au grand
angle est trop bruitée ; ~10 poses de 1,5 s suffisent en 2,8 mm). Grand
champ (fisheye) par défaut ; --narrow pour une focale longue.
"""
from __future__ import annotations

import argparse
import sys
import time

import cv2
import numpy as np
from astropy.io import fits

from backend.astrometry import skyshot

TMP = "/dev/shm/rpicamera3-solve-test.png"


def _mono(path: str) -> np.ndarray:
    d = fits.getdata(path)
    if d.ndim == 3:                      # RGB empilé (3, h, w)
        return d.astype(np.float32).sum(axis=0)
    h = fits.getheader(path)
    if "BAYERPAT" in h or "BAYER" in h:  # RAW Bayer : somme 2×2
        return skyshot.bayer_to_mono(d.astype(np.uint16)).astype(np.float32)
    return d.astype(np.float32)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--narrow", action="store_true", help="focale longue (pas de projection fisheye)")
    ap.add_argument("--deadline", type=float, default=30.0, help="délai de recherche, s")
    a = ap.parse_args()
    m = sum(_mono(f) for f in a.files) / len(a.files)
    lo, hi = np.percentile(m, (1, 99.8))
    g = np.clip((m - lo) / max(hi - lo, 1e-6), 0, 1) ** 0.5
    cv2.imwrite(TMP, (g * 255).astype(np.uint8))
    t = time.time()
    try:
        r = skyshot.solve_file(TMP, wide=not a.narrow, deadline_ms=a.deadline * 1000,
                               timeout_s=a.deadline + 30)
    except skyshot.SolverUnavailable as e:
        print("Service indisponible :", e)
        return 2
    dt = time.time() - t
    if r.get("status") != "solved":
        print(f"Non résolu en {dt:.1f} s ({len(a.files)} image(s)) : {r.get('status') or r.get('error')}")
        return 1
    print(f"Résolu en {dt:.1f} s ({len(a.files)} image(s) moyennée(s), {m.shape[1]}×{m.shape[0]} px)")
    print(f"  centre  AD {r['ra']:.3f}°  Déc {r['dec']:+.3f}°")
    print(f"  champ   {r['fov_width_deg']:.1f}° de large, {r['scale_arcsec']:.1f}″/px (image réduite)")
    print(f"  rotation {r.get('rotation_deg') or 0:.1f}°, {r.get('n_matches')} étoiles, erreur {r.get('rms_px') or 0:.2f} px")
    return 0


if __name__ == "__main__":
    sys.exit(main())

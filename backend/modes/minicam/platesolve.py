"""Plate solving via ASTAP (catalogues G05/D05 dans /opt/astap).

Porté de libastrostack/platesolve.py (Rpicamera2) : même appel CLI et même
lecture du .ini résultat ; les print() deviennent des logs. ASTAP choisit
lui-même G05 (champ large) ou D05 (champ étroit).

    solver = PlateSolver(pixel_size_um=2.9, max_stars=50)
    r = solver.solve(gray_or_bgr, focal_mm=176.0)
    if r.success: r.ra_deg, r.dec_deg
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass

import cv2
import numpy as np

log = logging.getLogger(__name__)

ASTAP_BIN = "astap"
ASTAP_CATALOG_DIR = "/opt/astap"
_DEFAULT_TIMEOUT = 30.0

# Un seul ASTAP à la fois (CPU) : une requête concurrente est refusée.
_solve_lock = threading.Lock()


@dataclass
class SolveResult:
    success: bool
    ra_deg: float = 0.0
    dec_deg: float = 0.0
    field_angle_deg: float = 0.0
    pixel_scale_arcsec: float = 0.0
    field_w_deg: float = 0.0
    field_h_deg: float = 0.0
    focal_mm_measured: float = 0.0   # 206.265 × pixel_um / échelle mesurée
    error: str = ""
    elapsed_s: float = 0.0
    wcs: dict | None = None          # {crval, crpix, cd} : pixels ↔ ciel (TAN)

    def as_dict(self) -> dict:
        return asdict(self)


class PlateSolver:
    def __init__(self, pixel_size_um: float = 2.9, max_stars: int = 500,
                 downsample: int = 0, timeout_s: float = _DEFAULT_TIMEOUT,
                 catalog_dir: str = ASTAP_CATALOG_DIR) -> None:
        self.pixel_size_um = pixel_size_um
        self.max_stars = max(10, int(max_stars))
        self.downsample = max(0, int(downsample))
        self.timeout_s = timeout_s
        self.catalog_dir = catalog_dir

    def plate_scale_arcsec(self, focal_mm: float) -> float:
        return 206.265 * self.pixel_size_um / focal_mm

    def solve(self, image: np.ndarray, focal_mm: float, hint_ra: float | None = None,
              hint_dec: float | None = None, hint_radius_deg: float = 180.0) -> SolveResult:
        if not _solve_lock.acquire(blocking=False):
            return SolveResult(success=False, error="Résolution déjà en cours")
        try:
            return self._solve(image, focal_mm, hint_ra, hint_dec, hint_radius_deg)
        finally:
            _solve_lock.release()

    def _solve(self, image, focal_mm, hint_ra, hint_dec, hint_radius_deg) -> SolveResult:
        t0 = time.time()
        scale = self.plate_scale_arcsec(focal_mm)
        h, w = image.shape[:2]
        fov_h_deg = scale * h / 3600.0
        gray = _to_gray(image)
        with tempfile.TemporaryDirectory(prefix="astap_solve_") as tmp:
            img_path = os.path.join(tmp, "input.fits")
            from astropy.io import fits as _fits
            _fits.PrimaryHDU(gray).writeto(img_path, overwrite=True)
            cmd = [ASTAP_BIN, "-f", img_path, "-fov", f"{fov_h_deg:.4f}",
                   "-r", f"{min(hint_radius_deg, 180.0):.1f}", "-d", self.catalog_dir,
                   "-z", str(self.downsample), "-s", str(self.max_stars)]
            if hint_ra is not None and hint_dec is not None and hint_radius_deg < 60.0:
                # ASTAP : RA en heures, SPD = 90 + Dec (distance au pôle sud)
                cmd += ["-ra", f"{hint_ra / 15.0:.6f}", "-spd", f"{90.0 + hint_dec:.4f}"]
            log.info("ASTAP : focale %.0f mm, %.2f\"/px, champ %.2f°", focal_mm, scale, fov_h_deg)
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                return SolveResult(success=False, error="Délai ASTAP dépassé", elapsed_s=time.time() - t0)
            except FileNotFoundError:
                return SolveResult(success=False, error="astap introuvable")
            for line in proc.stdout.decode(errors="replace").splitlines():
                if line.strip():
                    log.debug("[astap] %s", line)
            return _parse_ini(img_path.replace(".fits", ".ini"), w, h, scale,
                              self.pixel_size_um, time.time() - t0)


def _to_gray(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return image
    if image.dtype == np.uint16:
        return image[:, :, 1]   # vert : le moins bruité
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def _parse_ini(path: str, w: int, h: int, nominal_scale: float, pixel_um: float,
               elapsed: float) -> SolveResult:
    if not os.path.exists(path):
        return SolveResult(success=False, error="Pas de fichier .ini ASTAP", elapsed_s=elapsed)
    kv: dict[str, str] = {}
    with open(path) as f:
        for line in f:
            if "=" in line:
                k, _, v = line.strip().partition("=")
                kv[k.strip()] = v.strip()
    if kv.get("PLTSOLVD") != "T":
        return SolveResult(success=False, elapsed_s=elapsed,
                           error=kv.get("ERROR", kv.get("WARNING", "Pas de solution")))
    try:
        ra = float(kv["CRVAL1"]) % 360.0
        dec = float(kv["CRVAL2"])
        scale = abs(float(kv.get("CDELT1", -nominal_scale / 3600.0))) * 3600.0
        angle = float(kv.get("CROTA2", kv.get("CROTA1", 0.0)))
    except (KeyError, ValueError) as exc:
        return SolveResult(success=False, error=f"Lecture .ini : {exc}", elapsed_s=elapsed)
    wcs = None
    try:
        wcs = {"crval": (ra, dec),
               "crpix": (float(kv.get("CRPIX1", (w + 1) / 2)), float(kv.get("CRPIX2", (h + 1) / 2))),
               "cd": tuple(float(kv[k]) for k in ("CD1_1", "CD1_2", "CD2_1", "CD2_2"))}
    except (KeyError, ValueError):
        pass   # pas de matrice CD : centre et échelle seuls
    log.info("ASTAP OK RA=%.4f Dec=%.4f %.2f\"/px (%.1fs)", ra, dec, scale, elapsed)
    return SolveResult(success=True, ra_deg=ra, dec_deg=dec, field_angle_deg=angle,
                       pixel_scale_arcsec=scale, field_w_deg=scale * w / 3600.0,
                       field_h_deg=scale * h / 3600.0,
                       focal_mm_measured=206.265 * pixel_um / scale if scale > 0 else 0.0,
                       elapsed_s=elapsed, wcs=wcs)

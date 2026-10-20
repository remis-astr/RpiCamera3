"""Ramène les FITS RAW de Rpicamera3 d'avant le 2026-10-20 aux vraies valeurs.

Jusqu'au commit 7f17b73, la photo FITS et le timelapse/AllSky écrivaient le
RAW tel que livré par le Pi (12 bits justifié MSB, ×16) sous BITDEPTH = 12 :
le rejeu Live Stack et fits_file_source.js de Multicam décalent de nouveau de
16 - BITDEPTH et saturent. Ce script décale les données de ces fichiers vers
les vraies valeurs (÷16 pour du 12 bits), comme les FITS écrits depuis.

Un fichier n'est converti que s'il a la signature de l'ancien format : image
2D 16 bits avec BITDEPTH < 16 dont TOUTES les valeurs sont multiples de
2^(16 - BITDEPTH) (jamais le cas de vraies valeurs bruitées sur des millions
de pixels ; le maximum ne suffit pas : une image sombre à l'ancien format,
noir à 3200, reste sous 4095). Les autres (déjà convertis, empilements
float, fichiers d'autres logiciels) sont laissés tels quels : relancer le
script ne change rien. Sans --apply, il liste seulement.

    .venv/bin/python tools/convert_old_fits.py ~/rpicamera3            # liste
    .venv/bin/python tools/convert_old_fits.py ~/rpicamera3 --apply    # convertit
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import numpy as np
from astropy.io import fits


def old_format_shift(path: Path) -> tuple[int, str]:
    """(décalage à appliquer, raison) ; décalage 0 = fichier à laisser."""
    try:
        with fits.open(path) as hdul:
            hdr, data = hdul[0].header, hdul[0].data
            if data is None or data.ndim != 2 or hdr.get("BITPIX") != 16:
                return 0, "pas une image RAW 16 bits"
            bits = hdr.get("BITDEPTH")
            if not isinstance(bits, int) or not 8 <= bits < 16:
                return 0, "pas de BITDEPTH < 16"
            shift = 16 - bits
            a = np.asarray(data, dtype=np.int64)
            if (a & ((1 << shift) - 1)).any() or not a.any():
                return 0, f"déjà en vraies valeurs (max {a.max()})"
            return shift, f"ancien format (valeurs ×{1 << shift}, max {a.max()}, BITDEPTH {bits})"
    except Exception as exc:
        return 0, f"illisible : {exc}"


def convert(path: Path, shift: int) -> None:
    st = path.stat()
    with fits.open(path) as hdul:
        hdr = hdul[0].header.copy()
        data = (np.asarray(hdul[0].data, dtype=np.uint16) >> shift).astype(np.uint16)
    for key in ("BZERO", "BSCALE"):   # recalculés par astropy pour l'uint16
        hdr.remove(key, ignore_missing=True)
    hdr.add_history(f"Rpicamera3 convert_old_fits : donnees decalees de {shift} bits "
                    "(MSB-justifie -> vraies valeurs BITDEPTH)")
    tmp = path.with_name(path.name + ".tmp")
    fits.PrimaryHDU(data, header=hdr).writeto(tmp, overwrite=True)
    os.replace(tmp, path)
    os.utime(path, (st.st_atime, st.st_mtime))   # garde la date de prise de vue


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="+", type=Path, help="fichiers ou dossiers (parcourus récursivement)")
    ap.add_argument("--apply", action="store_true", help="convertir (sinon : liste seulement)")
    args = ap.parse_args()
    files = []
    for p in args.paths:
        p = p.expanduser()
        files += [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.suffix.lower() in (".fits", ".fit"))
    todo = 0
    for f in files:
        shift, why = old_format_shift(f)
        if not shift:
            print(f"  laissé    {f}  ({why})")
            continue
        todo += 1
        if args.apply:
            convert(f, shift)
            print(f"  converti  {f}  ({why})")
        else:
            print(f"  à convertir  {f}  ({why})")
    verb = "converti(s)" if args.apply else "à convertir (relancer avec --apply)"
    print(f"{todo} fichier(s) {verb} sur {len(files)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

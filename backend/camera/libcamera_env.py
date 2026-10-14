"""Bascule vers le libcamera custom (fork will12753, requis pour l'IMX585).

La libcamera Debian stock ne connaît pas l'IMX585. Rpicamera2 pointait déjà
vers ce build custom en /usr/local (voir RPiCamera2.py) — même logique ici,
appelée une fois avant le premier `import picamera2`.
"""
from __future__ import annotations

import os
import sys

_CUSTOM_SITE_PACKAGES = "/usr/local/lib/aarch64-linux-gnu/python3.11/site-packages"
_CUSTOM_LD_PATH = "/usr/local/lib/aarch64-linux-gnu"

_applied = False


def use_custom_libcamera() -> None:
    global _applied
    if _applied:
        return
    if _CUSTOM_SITE_PACKAGES not in sys.path:
        sys.path.insert(0, _CUSTOM_SITE_PACKAGES)
    existing = os.environ.get("LD_LIBRARY_PATH", "")
    if _CUSTOM_LD_PATH not in existing.split(":"):
        os.environ["LD_LIBRARY_PATH"] = f"{_CUSTOM_LD_PATH}:{existing}" if existing else _CUSTOM_LD_PATH
    _applied = True

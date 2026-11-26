"""Orientation par libcamera (Transform) sur l'IMX585 : ordre Bayer du RAW et
sens de l'image (repris de Multicam tools/flip_check.py).

Pour chaque Transform (0 aucun, 1 miroir gauche-droite, 2 miroir haut-bas,
3 = 180°) : format RAW annoncé par libcamera, image RAW moyennée, puis
- sens : plan vert comparé à celui de la référence (Transform 0) passé par
  les quatre retournements numpy ; le meilleur doit être celui demandé ;
- Bayer : moyenne de chaque site 2×2 comparée à celles de la référence
  (un retournement ne change pas les moyennes globales) → couleur du site (0,0).
Scène fixe et colorée (R ≠ B). Backend arrêté (caméra exclusive) :
    .venv/bin/python tools/flip_check_imx585.py [3856x2180|1928x1090|1920x1080] [gain] [pose_us]
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.camera.libcamera_env import use_custom_libcamera  # noqa: E402

SIZE = tuple(int(v) for v in (sys.argv[1] if len(sys.argv) > 1 else "1928x1090").split("x"))
GAIN = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0
EXP = int(sys.argv[3]) if len(sys.argv) > 3 else 20000
N = 6
SITES = ("00", "01", "10", "11")
FLIPS = {0: lambda a: a, 1: lambda a: a[:, ::-1], 2: lambda a: a[::-1, :], 3: lambda a: a[::-1, ::-1]}


def grab(t):
    from libcamera import Transform
    from picamera2 import Picamera2
    cam = Picamera2()
    cfg = cam.create_video_configuration(main={"size": (640, 360)},
                                         raw={"format": "SRGGB12", "size": SIZE, "unpacked": True},
                                         buffer_count=4, transform=Transform(hflip=t & 1, vflip=(t >> 1) & 1))
    cam.configure(cfg)
    fmt = cam.camera_configuration()["raw"]["format"]
    cam.set_controls({"AeEnable": False, "ExposureTime": EXP, "AnalogueGain": GAIN,
                      "FrameDurationLimits": (EXP, EXP)})
    cam.start()
    for _ in range(8):
        cam.capture_request().release()
    w, h = cam.camera_configuration()["raw"]["size"]
    acc = np.zeros((h, w), np.float64)
    for _ in range(N):
        acc += cam.capture_array("raw").view("<u2")[:h, :w] / 16.0
    cam.stop()
    cam.close()
    return fmt, acc / N


def sites(a):
    return np.array([a[0::2, 0::2].mean(), a[0::2, 1::2].mean(), a[1::2, 0::2].mean(), a[1::2, 1::2].mean()])


def green(a):
    return (a[0::2, 1::2] + a[1::2, 0::2]) / 2


def ncc(a, b):
    a = a - a.mean()
    b = b - b.mean()
    return float((a * b).sum() / np.sqrt((a * a).sum() * (b * b).sum()))


use_custom_libcamera()
ref = ref_s = None
for t in range(4):
    fmt, raw = grab(t)
    g, s = green(raw), sites(raw)
    if ref is None:
        ref, ref_s = g, s
    best = max(FLIPS, key=lambda k: ncc(g, FLIPS[k](ref)))
    match = [SITES[int(np.argmin(np.abs(ref_s - v)))] for v in s]
    print(f"Transform {t}: format {fmt}  sites {np.round(s, 1)}  ~ réf {match}  "
          f"sens = retournement {best} ({ncc(g, FLIPS[best](ref)):.3f})", flush=True)
print("référence (Transform 0) : sites [R(00) G(01) G(10) B(11)] =", np.round(ref_s, 1))

"""Linéarité et cadence du ClearHDR IMX585 face au mode normal.

Le ClearHDR lit chaque pixel à deux gains (HG/LG) et fusionne sur le capteur
au-delà d'un seuil : une cassure de la réponse à cet endroit fausserait
darks, flats et empilement. Rampe de poses sur une plage uniforme fixe
(flat), moyenne du patch central vert, écart à la droite ajustée sur le bas
de la rampe. Le WDR change les formats exposés : il est posé avant
d'ouvrir la caméra (CameraManager neuf), comme la taille roi.

--dark (bouchon) : bruit de lecture des deux modes par paires de poses, en
e- avec les gains de conversion mesurés (normal 9,6 e-/ADU12 à gain 1 ;
ClearHDR : pente ×1,51 sur l'échelle 16 bits relevée en flat), et dynamique.

Le backend doit être arrêté. Exemple :
    .venv/bin/python tools/test_imx585_hdr.py [--size 3856x2180] [--gain 1] [--dark]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.camera import sensor_ctrl  # noqa: E402
from backend.camera.libcamera_env import use_custom_libcamera  # noqa: E402

WDR_CTRL = 0x009A0915          # V4L2_CID_WIDE_DYNAMIC_RANGE
PATCH = 256


def green(raw: np.ndarray) -> np.ndarray:
    h, w = raw.shape
    y0, x0 = (h - PATCH) // 2 & ~1, (w - PATCH) // 2 & ~1
    return raw[y0:y0 + PATCH:2, x0 + 1:x0 + PATCH:2].astype(np.float64)


def ramp(hdr: bool, size, gain: float, frames: int):
    from picamera2 import Picamera2

    dev = sensor_ctrl.find_subdev("imx585")
    sensor_ctrl.set_ctrl(dev, WDR_CTRL, int(hdr))
    cam = Picamera2()
    rows = []
    try:
        fmt = "SRGGB16" if hdr else "SRGGB12"
        cam.configure(cam.create_still_configuration(
            raw={"size": size, "format": fmt, "unpacked": True}, buffer_count=3))
        cfg = cam.camera_configuration()["raw"]
        print(f"\n== {'ClearHDR' if hdr else 'normal'} : RAW {cfg['size']} {cfg['format']} "
              f"(capteur {cam.camera_configuration().get('sensor')})")
        cam.set_controls({"AeEnable": False, "AnalogueGain": gain, "ExposureTime": 1000,
                          "FrameDurationLimits": (100, 2_000_000)})
        cam.start()
        # cadence maximale à pose courte
        time.sleep(0.5)
        ts = [cam.capture_metadata()["SensorTimestamp"] for _ in range(30)]
        print(f"cadence à 1 ms de pose : {1e9 / np.median(np.diff(ts)):.1f} i/s")
        full = 65535.0
        exp = 50
        while exp <= 1_000_000:
            e = round(exp / 10_000) * 10_000 if exp >= 10_000 else int(exp)
            cam.set_controls({"ExposureTime": e})
            time.sleep(0.2 + 3 * e / 1e6)
            for _ in range(3):
                cam.capture_request().release()
            m = np.mean([green(cam.capture_array("raw").view("<u2")).mean() for _ in range(frames)])
            md = cam.capture_metadata()
            rows.append((md["ExposureTime"], m))
            if m > 0.97 * full:
                break
            exp *= 1.4
        cam.stop()
    finally:
        cam.close()
        sensor_ctrl.set_ctrl(dev, WDR_CTRL, 0)

    t = np.array([r[0] for r in rows], float)
    m = np.array([r[1] for r in rows])
    # droite sur la partie basse (5-25 % de la pleine échelle), noir = ordonnée à l'origine
    low = (m > 0.05 * full) & (m < 0.25 * full)
    if low.sum() < 2:
        low = m < 0.25 * full
    slope, black = np.polyfit(t[low], m[low], 1)
    print(f"noir ≈ {black:.0f} ADU16, pente {slope * 1000:.2f} ADU16/ms")
    print(f"{'pose µs':>9} {'moyenne':>9} {'% plage':>8} {'écart linéaire':>15}")
    for ti, mi in zip(t, m):
        dev_pct = 100 * (mi - black - slope * ti) / max(slope * ti, 1)
        print(f"{ti:>9.0f} {mi:>9.0f} {100 * mi / full:>7.1f}% {dev_pct:>+14.1f}%")


# e- par ADU16 à gain 1 (pixel natif) : normal = 9,6 e-/ADU12 ÷ 16 ; ClearHDR =
# même électrons pour 1,51× plus d'ADU16 (pente mesurée le 2026-10-20).
E_PER_ADU16 = {False: 9.6 / 16, True: 9.6 / 16 / 1.51}


def dark(hdr: bool, size, gain: float, pairs: int, exp_us: int = 20000):
    from picamera2 import Picamera2

    dev = sensor_ctrl.find_subdev("imx585")
    sensor_ctrl.set_ctrl(dev, WDR_CTRL, int(hdr))
    cam = Picamera2()
    try:
        cam.configure(cam.create_still_configuration(
            raw={"size": size, "format": "SRGGB16" if hdr else "SRGGB12", "unpacked": True}, buffer_count=3))
        cam.set_controls({"AeEnable": False, "AnalogueGain": gain, "ExposureTime": exp_us,
                          "FrameDurationLimits": (100, 2_000_000)})
        cam.start()
        time.sleep(0.8)
        for _ in range(3):
            cam.capture_request().release()
        means, noises = [], []
        for _ in range(pairs):
            a, b = (green(cam.capture_array("raw").view("<u2")) for _ in range(2))
            means.append((a.mean() + b.mean()) / 2)
            noises.append(np.std(a - b) / np.sqrt(2))
        cam.stop()
    finally:
        cam.close()
        sensor_ctrl.set_ctrl(dev, WDR_CTRL, 0)
    black, noise = float(np.mean(means)), float(np.mean(noises))
    k = E_PER_ADU16[hdr] / gain
    rn = noise * k
    well = (65535 - black) * k
    print(f"{'ClearHDR' if hdr else 'normal  '} gain {gain:g} : noir {black:7.0f} ADU16, bruit {noise:6.2f} ADU16 "
          f"= {rn:5.2f} e-, saturation ≈ {well:7.0f} e-, dynamique {np.log2(well / rn):5.2f} IL")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", default="3856x2180")
    ap.add_argument("--gain", type=float, default=1.0)
    ap.add_argument("--frames", type=int, default=4)
    ap.add_argument("--dark", action="store_true")
    args = ap.parse_args()
    size = tuple(int(v) for v in args.size.lower().split("x"))
    use_custom_libcamera()
    if args.dark:
        for hdr in (False, True):
            dark(hdr, size, args.gain, 6)
        return
    for hdr in (False, True):
        ramp(hdr, size, args.gain, args.frames)


if __name__ == "__main__":
    main()

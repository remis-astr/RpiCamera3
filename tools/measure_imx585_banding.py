"""Bandes de lignes (bruit de ligne temporel) de l'IMX585, même calcul que
A7S/tools/starvis2/pibanding.py pour l'IMX678 (comparaison directe).

Plan vert G (lignes R), N trames consécutives ; on retire la moyenne
temporelle de chaque pixel (le motif fixe disparaît), puis :
  bandes     = σ des moyennes de lignes (décalage de trame retiré)
  hors lignes = bruit pixel restant √(σ² − bandes²)
  rapport    = bandes / hors lignes (sans unité : comparable d'un capteur à l'autre)
  trame      = σ du décalage global d'une trame à l'autre
Valeurs en ADU 12 bits. Le backend doit être arrêté (caméra exclusive).

    .venv/bin/python tools/measure_imx585_banding.py [--size 3856x2180] [--poses 5,20,100,300]
        [--set lcg:16 --set hcg:3.25 ...]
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

HCG_CTRL = 0x00982906
HCG_FACTOR = 5.85
N = 10


def run(size, hcg, gain, poses, n):
    from picamera2 import Picamera2
    dev = sensor_ctrl.find_subdev("imx585")
    sensor_ctrl.set_ctrl(dev, HCG_CTRL, hcg)
    W, H = size
    cam = Picamera2()
    out = []
    try:
        cam.configure(cam.create_still_configuration(
            raw={"size": size, "format": "SRGGB12", "unpacked": True}, buffer_count=3))
        cam.set_controls({"AeEnable": False, "AwbEnable": False, "AnalogueGain": gain, "ExposureTime": 5000})
        cam.start()
        for ms in poses:
            us = int(ms * 1000)
            cam.set_controls({"ExposureTime": us, "FrameDurationLimits": (us + 2000, us + 2000)})
            for _ in range(6):
                cam.capture_request().release()
            fr = []
            for _ in range(n):
                req = cam.capture_request()
                a = req.make_array("raw").view("<u2")[:H, :W]
                md = req.get_metadata()
                req.release()
                fr.append(a[0::2, 1::2].astype(np.float64) / 16.0)
            a = np.stack(fr)
            r = a - a.mean(0)
            k = np.sqrt(n / (n - 1))
            sig = r.std() * k
            off = r.mean((1, 2))
            rows = (r.mean(2) - off[:, None]).std() * k
            cols = (r.mean(1) - off[:, None]).std() * k
            pix = np.sqrt(max(sig * sig - rows * rows, 0))
            g_md = md["AnalogueGain"]
            eff = g_md * (HCG_FACTOR if hcg else 1)
            e_adu = 9.6 / eff                     # e-/ADU12 mesuré au gain 1 LCG (2026-10-20)
            row = dict(size=f"{W}x{H}", hcg=hcg, gain=g_md, eff=eff, pose=md["ExposureTime"] / 1000,
                       trame_ms=md["FrameDuration"] / 1000, level=a.mean(), rows=rows, cols=cols,
                       pix=pix, ratio=rows / pix if pix else float("nan"), frame=off.std() * k,
                       rows_e=rows * e_adu)
            out.append(row)
            print(f"{W}x{H} {'HCG' if hcg else 'LCG'} g{g_md:6.2f} (eff ×{eff:6.1f}) pose {row['pose']:6.1f} ms "
                  f"trame {row['trame_ms']:6.1f} : niveau {row['level']:7.1f}, bandes {rows:5.2f} "
                  f"(≈{row['rows_e']:4.2f} e-), colonnes {cols:5.2f}, hors lignes {pix:6.2f}, "
                  f"rapport {row['ratio']:4.2f}, trame {row['frame']:5.2f}", flush=True)
        cam.stop()
    finally:
        cam.close()
        sensor_ctrl.set_ctrl(dev, HCG_CTRL, 0)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", action="append", default=None, help="mode RAW, ex. 3856x2180 (répétable)")
    ap.add_argument("--poses", default="5,20,100,300")
    ap.add_argument("--set", action="append", default=None, help="lcg:GAIN ou hcg:GAIN (gain analogique)")
    ap.add_argument("-n", type=int, default=N)
    args = ap.parse_args()
    use_custom_libcamera()
    sizes = [tuple(int(v) for v in s.lower().split("x")) for s in (args.size or ["3856x2180"])]
    sets = [(s.split(":")[0].lower() == "hcg", float(s.split(":")[1])) for s in (args.set or ["lcg:16"])]
    poses = [float(p) for p in args.poses.split(",")]
    for size in sizes:
        for hcg, g in sets:
            run(size, int(hcg), g, poses, args.n)
            time.sleep(0.5)


if __name__ == "__main__":
    main()

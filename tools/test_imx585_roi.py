"""Banc d'essai de la fenêtre libre IMX585 (mode roi du driver ≥ 2026-10-20).

Pour chaque taille (et avec/sans lecture rapide) : écrit les contrôles du
driver, ouvre une caméra neuve (CameraManager recréé dans le même
processus, comme CameraController.set_roi), vérifie la taille RAW livrée,
mesure la cadence réelle (SensorTimestamp) et cherche des défauts de
lecture (lignes ou colonnes aberrantes).

Le backend doit être arrêté (caméra exclusive) :
    .venv/bin/python tools/test_imx585_roi.py [--exp-us 500] [--frames 120]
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
from backend.camera.sensors import IMX585  # noqa: E402

SIZES = [(1024, 768), (640, 480), (512, 512), (400, 300), (256, 128), (1920, 400), (3856, 256)]


def defects(raw: np.ndarray) -> str:
    """Profil des moyennes de lignes/colonnes : un saut isolé > 8 σ trahit
    une lecture corrompue (fenêtre mal alignée, HMAX trop court)."""
    out = []
    for axis, name in ((1, "lignes"), (0, "colonnes")):
        prof = raw.astype(np.float32).mean(axis=axis)
        d = np.abs(np.diff(prof[::2]))          # même couleur Bayer
        mad = np.median(np.abs(d - np.median(d))) + 1e-3
        bad = int((d > np.median(d) + 8 * 1.4826 * mad).sum())
        if bad:
            out.append(f"{bad} {name} suspectes")
    return ", ".join(out) or "ok"


def run(size, fast, exp_us, frames):
    from picamera2 import Picamera2

    dev = sensor_ctrl.find_subdev("imx585")
    if not sensor_ctrl.has_ctrl(dev, IMX585.roi_ctrl_ids[0]):
        sys.exit("driver sans contrôles ROI : redémarrer après dkms install")
    for cid, v in zip(IMX585.crop_ctrl_ids, (0, 0)):
        sensor_ctrl.set_ctrl(dev, cid, v)
    for cid, v in zip(IMX585.roi_ctrl_ids, size):
        sensor_ctrl.set_ctrl(dev, cid, v)
    sensor_ctrl.set_ctrl(dev, IMX585.crop_fast_ctrl_id, int(fast))

    cam = Picamera2()
    try:
        cfg = cam.create_video_configuration(raw={"size": size, "format": "SRGGB12", "unpacked": True},
                                             main={"size": size}, buffer_count=6)
        cam.configure(cfg)
        got = tuple(cam.camera_configuration()["raw"]["size"])
        cam.set_controls({"ExposureTime": exp_us, "AnalogueGain": 4.0, "FrameDurationLimits": (100, exp_us)})
        cam.start()
        time.sleep(0.5)
        ts, raw = [], None
        for _ in range(frames):
            req = cam.capture_request()
            try:
                ts.append(req.get_metadata()["SensorTimestamp"])
                if raw is None:
                    stride = cam.camera_configuration()["raw"]["stride"]
                    raw = np.frombuffer(req.make_buffer("raw"), "<u2").reshape(-1, stride // 2)[:got[1], :got[0]].copy()
            finally:
                req.release()
        cam.stop()
    finally:
        cam.close()
    dt = np.diff(np.array(ts)) / 1e9
    fps = 1 / np.median(dt)
    drops = int((dt > 1.5 * np.median(dt)).sum())
    est = IMX585.crop_timing.fps(size, True, fast)
    print(f"{size[0]:>4}×{size[1]:<4} rapide={int(fast)}  RAW {got[0]}×{got[1]}"
          f"{'' if got == size else ' ≠ demandé !'}  {fps:7.1f} i/s (estimé {est:6.1f}, "
          f"{drops} trous)  défauts : {defects(raw)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp-us", type=int, default=500)
    ap.add_argument("--frames", type=int, default=120)
    args = ap.parse_args()
    use_custom_libcamera()
    for size in SIZES:
        for fast in (False, True):
            run(size, fast, args.exp_us, args.frames)


if __name__ == "__main__":
    main()

"""Bruit de lecture, gain de conversion et dynamique de l'IMX585, LCG vs HCG.

Méthode des paires (photon transfer) sur un patch central, canal vert :
le bruit temporel vient de la différence de deux poses identiques
(σ_diff / √2), insensible au bruit fixe. Deux passes au même temps de pose :

  1. obscurité (bouchon) :  --dark  → bruit de lecture en ADU, niveau de noir
  2. plage uniforme (flat, éclairage constant, intensité quelconque) : --flat ;
     la pose y est ajustée à chaque réglage pour viser ~2000 ADU (le bruit de
     lecture et le noir ne dépendent pas de la pose à ces durées)
     → e-/ADU = signal / variance de photons ; rapport final avec --report

Le backend doit être arrêté (caméra exclusive). Exemple :
    .venv/bin/python tools/measure_imx585_hcg.py --dark ~/hcg_dark.json
    .venv/bin/python tools/measure_imx585_hcg.py --flat ~/hcg_flat.json
    .venv/bin/python tools/measure_imx585_hcg.py --report ~/hcg_dark.json ~/hcg_flat.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.camera import sensor_ctrl  # noqa: E402
from backend.camera.libcamera_env import use_custom_libcamera  # noqa: E402

HCG_CTRL = 0x00982906          # V4L2_CID_USER_IMX585_BASE + 6 (« HCG Enable »)
GAINS = [1.0, 2.0, 3.3, 4.0, 8.0, 16.0, 32.0]
HCG_MIN_GAIN = 3.24            # le driver impose un code gain ≥ 34 en HCG
PATCH = 256                    # côté du patch central (px RAW)
FLAT_TARGET = 2000             # ADU 12 bits visés en flat (~50 % de la plage)
BLACK_GUESS = 200              # noir approximatif (ADU 12 bits) pour viser la pose


def green(raw: np.ndarray) -> np.ndarray:
    """Patch central, canal vert (RGGB : pixels G des lignes R), en ADU 12 bits."""
    h, w = raw.shape
    y0, x0 = (h - PATCH) // 2 & ~1, (w - PATCH) // 2 & ~1
    return raw[y0:y0 + PATCH:2, x0 + 1:x0 + PATCH:2].astype(np.float64) / 16.0


def measure(exp_us: int, pairs: int, flat: bool, size: tuple[int, int], gains: list[float]) -> list[dict]:
    from picamera2 import Picamera2

    dev = sensor_ctrl.find_subdev("imx585")
    rows = []
    for hcg in (0, 1):
        sensor_ctrl.set_ctrl(dev, HCG_CTRL, hcg)
        cam = Picamera2()
        try:
            cam.configure(cam.create_still_configuration(
                raw={"size": size, "format": "SRGGB12", "unpacked": True}, buffer_count=3))
            cam.set_controls({"AeEnable": False, "ExposureTime": exp_us,
                              "FrameDurationLimits": (100, 1_000_000)})
            cam.start()
            exp = exp_us
            for g in gains:
                if hcg and g < HCG_MIN_GAIN:
                    continue
                for _ in range(5 if flat else 1):
                    cam.set_controls({"AnalogueGain": g, "ExposureTime": int(exp)})
                    time.sleep(0.3 + 2 * exp / 1e6)
                    for _ in range(4):            # vider les trames d'avant le réglage
                        cam.capture_request().release()
                    m = green(cam.capture_array("raw").view("<u2")).mean()
                    if not flat or abs(m - FLAT_TARGET) < 0.1 * FLAT_TARGET:
                        break
                    ratio = (FLAT_TARGET - BLACK_GUESS) / max(m - BLACK_GUESS, 5)
                    exp = min(500_000, max(30, exp * min(ratio, 20)))
                    if exp >= 10_000:             # multiple de 10 ms : secteur 50 Hz, la lumière scintille à 100 Hz
                        exp = round(exp / 10_000) * 10_000
                means, noises = [], []
                for _ in range(pairs):
                    a, b = (green(cam.capture_array("raw").view("<u2")) for _ in range(2))
                    if flat:
                        # même niveau moyen : un scintillement ou une dérive de
                        # l'éclairage entre les deux poses ne compte pas en bruit
                        b = BLACK_GUESS + (b - BLACK_GUESS) * (a.mean() - BLACK_GUESS) / (b.mean() - BLACK_GUESS)
                    means.append((a.mean() + b.mean()) / 2)
                    noises.append(np.std(a - b) / math.sqrt(2))
                md = cam.capture_metadata()
                if max(means) > 3500:
                    print(f"HCG={hcg} gain={g:5.1f} : saturé ({max(means):.0f} ADU), ignoré")
                    continue
                rows.append({"hcg": hcg, "gain": g, "gain_md": md.get("AnalogueGain"),
                             "exp_us": md.get("ExposureTime"), "mean": float(np.mean(means)),
                             "noise": float(np.mean(noises))})
                print(f"HCG={hcg} gain={g:5.1f} (md {md.get('AnalogueGain', 0):.2f})  "
                      f"moyenne {rows[-1]['mean']:8.1f} ADU  bruit {rows[-1]['noise']:6.2f} ADU")
            cam.stop()
        finally:
            cam.close()
    sensor_ctrl.set_ctrl(dev, HCG_CTRL, 0)
    return rows


def report(dark: list[dict], flat: list[dict]) -> None:
    key = lambda r: (r["hcg"], r["gain"])  # noqa: E731
    dk = {key(r): r for r in dark}
    print(f"{'HCG':>3} {'gain':>5} {'e-/ADU':>7} {'lecture e-':>10} {'puits e-':>9} {'dyn. (IL)':>9}")
    for f in flat:
        d = dk.get(key(f))
        if not d:
            continue
        sig = f["mean"] - d["mean"]
        var = f["noise"] ** 2 - d["noise"] ** 2
        if sig <= 0 or var <= 0:
            continue
        k = sig / var                                   # e- par ADU
        rn = d["noise"] * k
        well = (4095 - d["mean"]) * k
        print(f"{f['hcg']:>3} {f['gain']:>5.1f} {k:>7.3f} {rn:>10.2f} {well:>9.0f} {math.log2(well / rn):>9.2f}")
    print("\nGain de conversion HCG/LCG au même gain analogique = rapport des e-/ADU.")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dark", type=Path)
    g.add_argument("--flat", type=Path)
    g.add_argument("--report", type=Path, nargs=2, metavar=("DARK", "FLAT"))
    ap.add_argument("--exp-us", type=int, default=20000)
    ap.add_argument("--pairs", type=int, default=4)
    # 1928x1090 = binning 2×2 numérique (moyenne de 4 px : variance /4, donc
    # e-/ADU et puits ×4, bruit de lecture ×2 par rapport au pixel natif)
    ap.add_argument("--size", default="3856x2180", help="mode RAW, ex. 3856x2180 (natif) ou 1928x1090")
    ap.add_argument("--gains", default=",".join(map(str, GAINS)))
    args = ap.parse_args()
    if args.report:
        report(*(json.loads(p.read_text()) for p in args.report))
        return
    use_custom_libcamera()
    size = tuple(int(v) for v in args.size.lower().split("x"))
    rows = measure(args.exp_us, args.pairs, flat=args.flat is not None, size=size,
                   gains=[float(g) for g in args.gains.split(",")])
    (args.dark or args.flat).write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()

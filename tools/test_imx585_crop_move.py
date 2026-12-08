"""Banc d'essai : déplacement de la fenêtre crop IMX585 PENDANT le flux.

Question posée avant d'écrire un suivi de planète (fenêtre qui suit la
dérive en mode Lucky) : quand on écrit Crop X/Y Offset sur le subdev en plein
flux (le driver réécrit PIX_HST/PIX_VST par I²C, sans maintien de
registres), le capteur prend-il la nouvelle position, avec combien d'images
de retard, et sort-il des images « à cheval » (haut à l'ancienne position,
bas à la nouvelle) ?

Méthode : fenêtre libre (mode roi) ouverte une fois, flux continu. Une série
de sauts de fenêtre est écrite pendant la capture ; le décalage réel de
chaque image est mesuré par corrélation de phase contre une image de
référence (image demi-résolution, somme des quadruplets Bayer), séparément
sur le haut et le bas de l'image pour repérer les images à cheval. La phase
Bayer est contrôlée par le rapport des moyennes des 4 plans.

Il faut une scène FIXE et texturée devant la caméra (objet éclairé, mire,
paysage par la fenêtre) : un capuchon ou un ciel uniforme ne donnent rien.

Le backend doit être arrêté (caméra exclusive) :
    .venv/bin/python tools/test_imx585_crop_move.py [--size 640x480] [--exp-us 2000]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.camera import sensor_ctrl  # noqa: E402
from backend.camera.libcamera_env import use_custom_libcamera  # noqa: E402
from backend.camera.sensors import IMX585  # noqa: E402

# Sauts de fenêtre (décalage absolu depuis le centre, px natifs) : axes
# séparés, diagonale, petits pas de 4 px (pas du driver), pas non aligné
# (doit être arrondi au multiple de 4 sans changer la phase Bayer), retour.
MOVES = [(64, 0), (64, 48), (0, 48), (0, 0), (4, 0), (8, 4), (6, 2), (0, 0),
         (-128, -96), (0, 0)]
FRAMES_PER_MOVE = 40


def half_lum(raw: np.ndarray) -> np.ndarray:
    """Image demi-résolution : somme des 4 pixels de chaque quadruplet Bayer."""
    r = raw.astype(np.float32)
    return r[0::2, 0::2] + r[0::2, 1::2] + r[1::2, 0::2] + r[1::2, 1::2]


def bayer_means(raw: np.ndarray) -> np.ndarray:
    return np.array([raw[i::2, j::2].mean() for i in (0, 1) for j in (0, 1)], dtype=np.float64)


def phase_shift(ref: np.ndarray, img: np.ndarray) -> tuple[int, int, float]:
    """Décalage entier (dx, dy) de `img` par rapport à `ref` (contenu déplacé
    de +dx vers la droite) et netteté du pic (pic / moyenne des valeurs)."""
    win = np.outer(np.hanning(ref.shape[0]), np.hanning(ref.shape[1])).astype(np.float32)
    a = np.fft.rfft2((ref - ref.mean()) * win)
    b = np.fft.rfft2((img - img.mean()) * win)
    cross = b * np.conj(a)
    # Blanchiment partiel (|.|^0,5) et passe-bas : la corrélation de phase
    # pure donne autant de poids au bruit des hautes fréquences qu'au détail.
    fy = np.fft.fftfreq(ref.shape[0])[:, None]
    fx = np.fft.rfftfreq(ref.shape[1])[None, :]
    cross = cross / (np.sqrt(np.abs(cross)) + 1e-9) * np.exp(-(fx ** 2 + fy ** 2) / (2 * 0.15 ** 2))
    corr = np.fft.irfft2(cross, s=ref.shape)
    iy, ix = np.unravel_index(int(np.argmax(corr)), corr.shape)
    h, w = corr.shape
    dy = iy - h if iy > h // 2 else iy
    dx = ix - w if ix > w // 2 else ix
    return int(dx), int(dy), float(corr.max() / (np.abs(corr).mean() + 1e-9))


def window_offset(ref: np.ndarray, img: np.ndarray) -> tuple[int, int, float]:
    """Déplacement de la FENÊTRE (px natifs) déduit du contenu : la fenêtre
    va à droite de d → le contenu part à gauche de d (2 px natifs par px
    demi-résolution)."""
    dx, dy, q = phase_shift(ref, img)
    return -2 * dx, -2 * dy, q


def expected(move: tuple[int, int], size: tuple[int, int]) -> tuple[int, int]:
    """Déplacement réellement programmé par rapport à la fenêtre centrée,
    comme imx585_crop_start : départ = (matrice - taille)/2 + décalage,
    borné puis aligné sur 4 px (& ~3) — le départ centré lui-même ne tombe
    pas toujours sur un multiple de 4 (2180 - 480 = 1700 → 850 → 848)."""
    out = []
    for off, n, native in zip(move, size, IMX585.raw_size):
        base = (native - n) // 2
        start = min(max(base + off, 0), native - n)
        out.append((start & ~3) - (base & ~3))
    return out[0], out[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", default="640x480", help="fenêtre libre LxH (défaut 640x480)")
    ap.add_argument("--exp-us", type=int, default=2000)
    ap.add_argument("--gain", type=float, default=4.0)
    ap.add_argument("--fast", type=int, default=1, help="lecture rapide des crops (1/0)")
    ap.add_argument("--save", default="", help="enregistre la 1re image RAW (.npy) pour contrôle")
    args = ap.parse_args()
    size = tuple(int(v) for v in args.size.lower().split("x"))

    use_custom_libcamera()
    from picamera2 import Picamera2

    dev = sensor_ctrl.find_subdev("imx585")
    if dev is None or not sensor_ctrl.has_ctrl(dev, IMX585.roi_ctrl_ids[0]):
        sys.exit("subdev imx585 sans contrôles ROI (driver trop ancien ?)")
    cx, cy = IMX585.crop_ctrl_ids
    for cid, v in ((cx, 0), (cy, 0), *zip(IMX585.roi_ctrl_ids, size)):
        sensor_ctrl.set_ctrl(dev, cid, v)
    sensor_ctrl.set_ctrl(dev, IMX585.crop_fast_ctrl_id, int(bool(args.fast)))

    cam = Picamera2()
    frames = []            # (SensorTimestamp ns, raw)
    writes = []            # (monotonic ns juste après l'écriture, move)
    try:
        cfg = cam.create_video_configuration(raw={"size": size, "format": "SRGGB12", "unpacked": True},
                                             main={"size": size}, buffer_count=6)
        cam.configure(cfg)
        got = tuple(cam.camera_configuration()["raw"]["size"])
        if got != size:
            sys.exit(f"RAW livré {got} ≠ demandé {size}")
        stride = cam.camera_configuration()["raw"]["stride"]
        cam.set_controls({"ExposureTime": args.exp_us, "AnalogueGain": args.gain,
                          "FrameDurationLimits": (100, args.exp_us + 1000)})
        cam.start()
        time.sleep(0.5)

        def grab(n):
            for _ in range(n):
                req = cam.capture_request()
                try:
                    ts = req.get_metadata()["SensorTimestamp"]
                    raw = np.frombuffer(req.make_buffer("raw"), "<u2").reshape(-1, stride // 2)[:size[1], :size[0]].copy()
                finally:
                    req.release()
                frames.append((ts, raw))

        grab(FRAMES_PER_MOVE)                       # référence, fenêtre centrée
        for move in MOVES:
            sensor_ctrl.set_ctrl(dev, cx, move[0])
            sensor_ctrl.set_ctrl(dev, cy, move[1])
            writes.append((time.monotonic_ns(), move))
            grab(FRAMES_PER_MOVE)
        cam.stop()
    finally:
        cam.close()
        for cid in (cx, cy):
            sensor_ctrl.set_ctrl(dev, cid, 0)

    ts = np.array([f[0] for f in frames], dtype=np.int64)
    dt = np.diff(ts) / 1e6
    print(f"Fenêtre {size[0]}×{size[1]}, lecture rapide {args.fast}, {len(frames)} images, "
          f"trame médiane {np.median(dt):.2f} ms, {int((dt > 1.5 * np.median(dt)).sum())} trous")

    lums = [half_lum(r) for _, r in frames]
    ref = lums[FRAMES_PER_MOVE // 2]
    h = ref.shape[0]
    top, bot = slice(0, h // 2), slice(h // 2, h)
    ref_bayer = bayer_means(frames[FRAMES_PER_MOVE // 2][1])
    ref_ratio = ref_bayer / ref_bayer.mean()

    lvl = frames[0][1]
    print(f"Niveau : moyenne {lvl.mean():.0f}, p1 {np.percentile(lvl, 1):.0f}, p99 {np.percentile(lvl, 99):.0f} (ADU 16 bits)")
    if args.save:
        np.save(args.save, frames[0][1])
    q_ref = [window_offset(ref, l)[2] for l in lums[:FRAMES_PER_MOVE]]
    print(f"Netteté de la corrélation (référence) : médiane {np.median(q_ref):.0f} "
          f"(< ~20 : scène trop uniforme ou qui bouge, résultats non fiables)")

    frame_ms = float(np.median(dt))
    tol = 2                 # px natifs : bruit de mesure de la corrélation
    near = lambda p, q: abs(p[0] - q[0]) <= tol and abs(p[1] - q[1]) <= tol  # noqa: E731
    pos = (0, 0)
    for k, (t_write, move) in enumerate(writes):
        exp = expected(move, size)
        start = FRAMES_PER_MOVE * (k + 1)
        end = min(start + FRAMES_PER_MOVE, len(frames))
        # Chronologie : position mesurée de chaque image, regroupée par plages.
        runs, first_ok, torn, odd = [], None, [], []
        for i in range(start - 3, end):
            full = window_offset(ref, lums[i])[:2]
            tag = "nouv" if near(full, exp) else "anc" if near(full, pos) else f"{full}"
            if tag == "nouv" and first_ok is None and i >= start - 3:
                first_ok = i
            if first_ok is not None and tag != "nouv":
                odd.append((i, full))
            # À cheval : haut et bas en désaccord d'au moins la moitié du saut
            jump = max(abs(exp[0] - pos[0]), abs(exp[1] - pos[1]))
            t_off = window_offset(ref[top], lums[i][top])[:2]
            b_off = window_offset(ref[bot], lums[i][bot])[:2]
            if jump >= 8 and (near(t_off, pos) and near(b_off, exp) or near(t_off, exp) and near(b_off, pos)):
                torn.append((i, t_off, b_off))
            if runs and runs[-1][0] == tag:
                runs[-1][2] = i - start
            else:
                runs.append([tag, i - start, i - start])
        line = "  ".join(f"[{a:+d}..{b:+d}] {t}" for t, a, b in runs)
        print(f"\nSaut {pos} → {move} (programmé {exp}) : {line}")
        if first_ok is not None:
            rel = (frames[first_ok][0] - t_write) / 1e6
            print(f"  1re image à la nouvelle position : n° {first_ok - start:+d} "
                  f"(début de trame {rel:+.1f} ms après l'écriture, trame {frame_ms:.1f} ms)")
        else:
            print("  nouvelle position jamais atteinte")
        for i, off in odd[:5]:
            print(f"  après coup, position {off} à l'image {i - start:+d}")
        for i, t_off, b_off in torn:
            print(f"  À CHEVAL : image {i - start:+d} haut {t_off} / bas {b_off}")
        ratio = bayer_means(frames[end - 1][1])
        ratio = ratio / ratio.mean()
        drift = float(np.abs(ratio - ref_ratio).max())
        print(f"  plans Bayer R/G/G/B normalisés : écart {drift:.3f} (le contenu change aussi)")
        pos = exp

    log = subprocess.run(["sh", "-c", "(sudo -n dmesg || journalctl -k -b) 2>/dev/null | grep -i 'imx585.*CROP' | tail -n 12"],
                         capture_output=True, text=True).stdout.strip()
    if log:
        print("\nJournal du driver :\n" + log)


if __name__ == "__main__":
    main()

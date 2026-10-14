"""Comparaison NCC multi-points (notre moteur) vs décalage global FFT,
sur les mêmes frames sélectionnées, même stretch — pour juger si
l'alignement multi-points apporte vraiment un gain visible.

Usage : PYTHONPATH=<repo> python compare_ncc_fft.py <fichier.ser> [dossier_sortie]

Résultat sur la vidéo Jupiter ZWO ASI224MC (2026-10-14, 500 frames, top 50) :
  ncc     : sharpness=0.02058   (alignement multi-points, notre moteur)
  noalign : sharpness=0.01598   (empilement sans alignement)
  fft     : sharpness=0.01147   (décalage global par corrélation de phase)
→ le multi-points gagne nettement ; le FFT global est ici même pire que pas
  d'alignement (il accroche de faux décalages globaux). Confirmé visuellement.
"""
import os
import sys

import cv2
import numpy as np

from backend.capture.ser import SerReader
from backend.modes.lucky_stack import halide_bindings as hb, ap_grid
from backend.modes.lucky_stack.bayer_planes import split_rggb, merge_rggb
from backend.modes.lucky_stack.displacement_field import DisplacementFieldBuilder
from backend.modes.lucky_stack.engine import estimate_black_level

path = sys.argv[1] if len(sys.argv) > 1 else '/home/admin/Downloads/2022-09-10-0649_2-GB-L-Jup_ZWO ASI224MC.ser'
out = sys.argv[2] if len(sys.argv) > 2 else '.'
os.makedirs(out, exist_ok=True)
N_SELECT = 50
BL_SCALE = 1.0

# 1. Charger + scorer toutes les frames, garder les N meilleures (bayer BL-soustrait + g1)
with SerReader(path) as r:
    n = min(500, r.n_frames)
    frames = []
    bl = None
    for i in range(n):
        raw = r.frame(i)
        if bl is None:
            bl = estimate_black_level(raw, BL_SCALE)
        bayer_bl, g1 = hb.raw_preprocess(raw, *bl, BL_SCALE)
        score = hb.sharpness_mc(g1)
        frames.append((score, bayer_bl, g1))

frames.sort(key=lambda t: t[0], reverse=True)
top = frames[:N_SELECT]
ref_bayer, ref_g1 = top[0][1], top[0][2]
h2, w2 = ref_g1.shape

def stretch_crop(rgb, tag):
    h,w = rgb.shape[:2]; cy,cx=h//2,w//2
    crop = rgb[max(0,cy-120):cy+120, max(0,cx-120):cx+120]
    crop = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    mn, mx = np.percentile(crop, 1), np.percentile(crop, 99.5)
    c8 = np.clip((crop-mn)/(mx-mn)*255, 0, 255).astype(np.uint8)
    cv2.imwrite(f'{out}/cmp_{tag}.png', cv2.cvtColor(c8, cv2.COLOR_RGB2BGR))

# 2a. NCC multi-points
positions = ap_grid.filter_by_quality(ap_grid.build_grid(w2,h2), ref_g1, (255.0)*BL_SCALE)
apx, apy = positions[:,0].astype(np.int32), positions[:,1].astype(np.int32)
fb = DisplacementFieldBuilder()
accs = [np.zeros((h2,w2),dtype=np.float64) for _ in range(4)]
tw = 0.0
for score, bayer_bl, g1 in top:
    if g1 is ref_g1:
        dx=np.zeros(len(apx),np.float32); dy=np.zeros(len(apx),np.float32); q=np.ones(len(apx),np.float32)
    else:
        dx,dy,q = hb.ncc_align(ref_g1, g1, apx, apy, 20, 12)
    fb.precompute(h2,w2,positions,q,0.3)
    mx_,my_ = fb.build_remap(h2,w2,positions,dx,dy,q,0.3)
    planes = split_rggb(bayer_bl)
    wgt = max(score/top[0][0]*(0.5+0.5*float(q.mean())), 1e-6)
    for k,p in enumerate(planes):
        accs[k] += cv2.remap(p.astype(np.float32),mx_,my_,cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT,borderValue=0)*wgt
    tw += wgt
ncc_bayer = merge_rggb(*[(a/tw).astype(np.float32) for a in accs])
stretch_crop(hb.debayer_f32(ncc_bayer), 'ncc')

# 2b. Décalage global FFT (phaseCorrelate sur G1, appliqué ×2 sur Bayer)
accs = [np.zeros((h2,w2),dtype=np.float64) for _ in range(4)]
tw = 0.0
for score, bayer_bl, g1 in top:
    (dx,dy),_ = cv2.phaseCorrelate(ref_g1.astype(np.float32), g1.astype(np.float32))
    planes = split_rggb(bayer_bl)
    M = np.float32([[1,0,dx],[0,1,dy]])
    wgt = max(score/top[0][0], 1e-6)
    for k,p in enumerate(planes):
        accs[k] += cv2.warpAffine(p.astype(np.float32),M,(w2,h2))*wgt
    tw += wgt
fft_bayer = merge_rggb(*[(a/tw).astype(np.float32) for a in accs])
stretch_crop(hb.debayer_f32(fft_bayer), 'fft')

# 2c. Sans alignement (référence basse)
accs = [np.zeros((h2,w2),dtype=np.float64) for _ in range(4)]
tw=0.0
for score, bayer_bl, g1 in top:
    planes = split_rggb(bayer_bl)
    wgt = max(score/top[0][0],1e-6)
    for k,p in enumerate(planes): accs[k]+=p.astype(np.float32)*wgt
    tw+=wgt
noalign_bayer = merge_rggb(*[(a/tw).astype(np.float32) for a in accs])
stretch_crop(hb.debayer_f32(noalign_bayer), 'noalign')

# Métrique de netteté sur le stack final (sharpness_mc du G1 du stack)
for tag, by in [('ncc',ncc_bayer),('fft',fft_bayer),('noalign',noalign_bayer)]:
    g1s = np.ascontiguousarray(by[0::2,1::2])
    print(f'{tag}: sharpness={hb.sharpness_mc(g1s):.5f}')
print('APs utilises (NCC):', len(positions))

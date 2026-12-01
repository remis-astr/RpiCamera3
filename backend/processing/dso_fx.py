"""Débruitage du fond et finesse des détails du ciel profond (Live Stack,
Galaxy) — portage de web/multicam/render_fx.js (waveletDenoise,
microContrast, starMask), mêmes constantes, pour que le Pi et les pages
Multicam donnent le même rendu à réglages égaux.

- Débruitage (esprit VeraLux Silentium), sur la luminance LINÉAIRE
  I = (R+G+B)/3 : plans d'ondelettes à trous (B3-spline, 4 niveaux) seuillés
  en douceur à 3·force·σ de leur bruit ; le seuil est multiplié par une porte
  = 1 sur le fond, 0 dès que le signal moyen sur 4 px dépasse 6 σ → le fond
  est nettoyé, l'objet intact. L'écart I' − I est ajouté aux trois canaux.
- Finesse des détails (esprit VeraLux Revela), sur la luminance ÉTIRÉE :
  plans 1–2 (texture) × (1 + 1,5·a), plans 3–5 (structure) × (1 + a), là
  seulement où le signal étendu (moyenne sur 12 px) dépasse 3 σ et loin des
  étoiles (chapeau haut-de-forme dilaté) — pas d'anneaux, pas de grain
  amplifié. Les canaux sont multipliés par fI'/fI (couleur gardée).

Force et gain vont de 0 (désactivé) à 1 (100 % de la page Multicam).
Les passes pleine image sont faites par OpenCV.
"""
from __future__ import annotations

import math

import cv2
import numpy as np

from backend.processing.wavelets import _atrous_blur

# σ de chaque plan d'ondelettes pour un bruit blanc gaussien unité
STARLET_NOISE = (0.889, 0.200, 0.086, 0.041, 0.020, 0.010)
DENOISE_LEVELS, DETAIL_LEVELS = 4, 5
DENOISE_RADIUS, DETAIL_RADIUS = 4, 12      # rayon de la carte de signal (px)
SQRT_PI = math.sqrt(math.pi)


def _step(n: int) -> int:
    """Pas d'échantillonnage : ≈ 60 000 points (statistiques du fond)."""
    return max(3, math.ceil(math.sqrt(n / 60000)))


def _plane_noise(x: np.ndarray) -> float:
    """σ du bruit d'après le premier plan d'ondelettes (MAD robuste)."""
    st = _step(x.size)
    d = (x[::st, ::st] - _atrous_blur(x, 1)[::st, ::st]).ravel()
    m = float(np.median(d))
    return max(1.4826 * float(np.median(np.abs(d - m))) / STARLET_NOISE[0], 1e-12)


def _bg(x: np.ndarray) -> float:
    st = _step(x.size) + 1
    return float(np.median(x[::st, ::st]))


def _blur(x: np.ndarray, sigma: float) -> np.ndarray:
    """Flou ≈ gaussien (blurSig) : gaussienne exacte jusqu'à σ = 4, trois
    flous boîte au-delà (coût indépendant du rayon : σ = 12 en 23 ms au lieu
    de 72 en 1080p)."""
    if sigma <= 4.0:
        return cv2.GaussianBlur(x, (0, 0), sigma, borderType=cv2.BORDER_REFLECT)
    r = max(1, round((math.sqrt(4 * sigma * sigma + 1) - 1) / 2))
    k = (2 * r + 1, 2 * r + 1)
    for _ in range(3):
        x = cv2.blur(x, k, borderType=cv2.BORDER_REFLECT)
    return x


def _atrous(x: np.ndarray, step: int) -> np.ndarray:
    """Flou à trous. Au pas 16, le noyau dilaté a 65 coefficients dont 5
    utiles : on filtre plutôt chacune des 16×16 sous-grilles au pas 1 (même
    calcul, bords à part) — 47 → 27 ms en 1080p."""
    if step < 16:
        return _atrous_blur(x, step)
    h, w = x.shape
    H, W = -(-h // step) * step, -(-w // step) * step
    p = cv2.copyMakeBorder(x, 0, H - h, 0, W - w, cv2.BORDER_REPLICATE) if (H, W) != (h, w) else x
    sub = p.reshape(H // step, step, W // step, step).transpose(1, 3, 0, 2).reshape(step * step, H // step, W // step)
    out = np.empty_like(sub)
    for i in range(step * step):
        out[i] = _atrous_blur(np.ascontiguousarray(sub[i]), 1)
    return out.reshape(step, step, H // step, W // step).transpose(2, 0, 3, 1).reshape(H, W)[:h, :w]


def _clamp01(x: np.ndarray) -> np.ndarray:
    return np.clip(x, 0.0, 1.0, out=x)


def lum(rgb: np.ndarray) -> np.ndarray:
    return cv2.transform(rgb, np.full((1, 3), 1.0 / 3.0, np.float32))


def denoise_lum(I: np.ndarray, strength: float) -> np.ndarray:
    """Luminance linéaire → luminance au fond débruité (waveletDenoise)."""
    sig, bg = _plane_noise(I), _bg(I)
    K = 2.0 * SQRT_PI * DENOISE_RADIUS / sig       # moyenne sur 4 px → unités de σ
    gate = _blur(I, DENOISE_RADIUS)
    gate = _clamp01(1.0 - ((gate - bg) * K - 2.0) / 4.0)
    # Seuil doux d − clip(d, ±t) ; la somme des plans se télescope
    # (Σ dⱼ + résidu = I) : résultat = I − Σ clip(dⱼ, ±tⱼ).
    acc = np.zeros_like(I)
    c = I
    for j in range(DENOISE_LEVELS):
        sm = _atrous(c, 1 << j)
        t = gate * np.float32(3.0 * strength * sig * STARLET_NOISE[j])
        acc += np.clip(cv2.subtract(c, sm), -t, t)
        c = sm
    return cv2.subtract(I, acc)


def star_top(fI: np.ndarray) -> tuple[np.ndarray, int]:
    """Chapeau haut-de-forme blanc (fI − ouverture carrée de côté k) et k."""
    k = 2 * max(1, round(fI.shape[1] / 600)) + 1
    ker = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    top = fI - cv2.morphologyEx(fI, cv2.MORPH_OPEN, ker, borderType=cv2.BORDER_REPLICATE)
    np.maximum(top, 0.0, out=top)
    return top, k


def detail_lum(fI: np.ndarray, amount: float) -> np.ndarray:
    """Luminance étirée [0, 1] → détails renforcés (microContrast)."""
    sig, bg = _plane_noise(fI), _bg(fI)
    K = 2.0 * SQRT_PI * DETAIL_RADIUS / sig
    top, k = star_top(fI)
    s40 = _clamp01(top * 40.0)
    st = _blur(cv2.dilate(s40, cv2.getStructuringElement(cv2.MORPH_RECT, (2 * k + 1, 2 * k + 1)),
                          borderType=cv2.BORDER_REPLICATE), k / 2.0)
    act = _blur(fI, DETAIL_RADIUS)
    act = _clamp01(((act - bg) * K - 3.0) / 6.0) * (1.0 - np.minimum(st, 1.0))
    # Σ (cⱼ − cⱼ₊₁)(1 + gⱼ·act) + c₅ se télescope (Σ dⱼ + c₅ = fI) :
    # fI + a·act·(1,5·(fI − c₂) + (c₂ − c₅)) = fI + a·act·(1,5·fI − 0,5·c₂ − c₅)
    c = fI
    for j in range(DETAIL_LEVELS):
        c = _atrous(c, 1 << j)
        if j == 1:
            c2 = c
    boost = cv2.addWeighted(fI, 1.5, c2, -0.5, 0.0)
    boost = cv2.subtract(boost, c)
    out = cv2.scaleAdd(cv2.multiply(act, boost), float(amount), fI)
    return cv2.max(out, 0.0)


def denoise_rgb(rgb: np.ndarray, strength: float) -> np.ndarray:
    """Stack linéaire RGB : ΔL du débruitage ajouté aux trois canaux."""
    if strength <= 0:
        return rgb
    I = lum(rgb)
    d = denoise_lum(I, strength) - I
    return cv2.add(rgb, cv2.merge([d, d, d]))


def detail_rgb(img: np.ndarray, amount: float) -> np.ndarray:
    """Image étirée RGB float [0, 1] : canaux × fI'/fI, teinte gardée."""
    if amount <= 0:
        return img
    fI = lum(img)
    f2 = detail_lum(fI, amount)
    eps = np.float32(1e-4)
    k = (f2 + eps) / (fI + eps)
    out = cv2.multiply(img, cv2.merge([k, k, k]))
    c0, c1, c2 = cv2.split(out)
    m = cv2.max(cv2.max(c0, c1), c2)
    if float(m.max()) > 1.0:                        # hors gamut : teinte conservée
        r = cv2.min(1.0 / cv2.max(m, 1e-12), 1.0)
        out = cv2.multiply(out, cv2.merge([r, r, r]))
    return np.maximum(out, 0.0)

"""Étirement d'affichage des stacks — implémentation unique, réglages par mode.

Chaque mode garde SES paramètres (StretchParams) : le planétaire, le ciel
profond et la galaxie ne s'étirent pas pareil. Ce module ne fait que le
calcul, porté de stretch.py de Rpicamera2 (gamma/percentile, asinh, GHS).

Principe : après normalisation par percentiles (noir/blanc), chaque méthode
est une courbe 1D monotone de [0,1] dans [0,1]. On l'échantillonne une fois
en LUT (LUT_SIZE points) puis on indexe — le GHS par pixel de Rpicamera2
(float64, 4 régions masquées) coûtait > 1 s par image 1080p sur le Pi.

L'étirement est global (mêmes bornes pour R, V, B) : il préserve la balance
des couleurs du stack. Les percentiles sont estimés sur un sous-échantillon.

Méthode « auto » (ciel profond, portée de web/multicam/auto_stretch.js) :
arcsinh à couleurs préservées (Lupton et al. 2004) — la courbe porte sur la
luminance I = (R+G+B)/3 et les trois canaux sont multipliés par le même
facteur f(I)/I : teintes et rapports de couleur gardés, le cœur des étoiles
et des galaxies ne délave plus en blanc. Bornes déduites de l'image : noir
de chaque canal = médiane − 2,8 σ (fond neutre), blanc = quantile 99,995 %
de la luminance, force β telle que le fond tombe au niveau visé (auto_target).
Dépassement de 1 : les trois canaux réduits ensemble (teinte gardée).

stretch_f32 rend du float [0, 1] (Galaxy filtre sans quantification 8 bits) ;
stretch_u8 en est la version 8 bits.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import cv2
import numpy as np

LUT_SIZE = 4096
LUT_SIZE_F = 65536          # LUT de la sortie float (pas de marches visibles)
METHODS = ("gamma", "asinh", "ghs", "auto")
AUTO_SHADOWS = -2.8         # noir = médiane − 2,8 σ (comme auto_stretch.js)


@dataclass
class StretchParams:
    method: str = "gamma"      # gamma | asinh | ghs
    black_pct: float = 1.0     # percentile ramené au noir
    white_pct: float = 99.8    # percentile ramené au blanc
    gamma: float = 0.5         # gamma (méthode gamma)
    asinh_factor: float = 10.0 # force asinh (5-50 typique)
    ghs_D: float = 3.0         # GHS : force de l'étirement
    ghs_b: float = 0.13        # GHS : intensité locale
    ghs_SP: float = 0.2        # GHS : point de symétrie
    ghs_LP: float = 0.0        # GHS : protection des ombres (≤ SP)
    ghs_HP: float = 1.0        # GHS : protection des hautes lumières (≥ SP)
    auto_target: float = 0.15  # auto : niveau visé pour le fond de ciel (0-1)

    def update(self, **kwargs) -> None:
        for k, v in kwargs.items():
            if v is not None and hasattr(self, k):
                setattr(self, k, v)
        if self.method not in METHODS:
            self.method = "gamma"

    def as_dict(self) -> dict:
        return asdict(self)


# ── Courbes 1D sur [0,1] ─────────────────────────────────────────────────
def _ghs_curve(x: np.ndarray, D: float, b: float, SP: float, LP: float, HP: float) -> np.ndarray:
    """Generalized Hyperbolic Stretch (ghsastro.co.uk), formulation de
    Rpicamera2 : T de base selon b, symétrie autour de SP, segments
    linéaires de protection sous LP et au-dessus de HP, normalisé [0,1]."""
    eps = 1e-10
    if abs(D) < eps:
        return x
    LP = max(0.0, min(LP, SP))
    HP = max(SP, min(HP, 1.0))

    def T(v):
        v = np.asarray(v, dtype=np.float64)
        if abs(b + 1.0) < eps:
            return np.log1p(D * v)
        if b < 0:
            return (1.0 - np.power(np.maximum(1.0 - b * D * v, eps), (b + 1.0) / b)) / (D * (b + 1.0))
        if abs(b) < eps:
            return 1.0 - np.exp(-D * v)
        if abs(b - 1.0) < eps:
            return 1.0 - 1.0 / (1.0 + D * v)
        return 1.0 - np.power(np.maximum(1.0 + b * D * v, eps), -1.0 / b)

    def Tp(v):
        v = np.asarray(v, dtype=np.float64)
        if abs(b + 1.0) < eps:
            return D / (1.0 + D * v)
        if b < 0:
            return np.power(np.maximum(1.0 - b * D * v, eps), 1.0 / b)
        if abs(b) < eps:
            return D * np.exp(-D * v)
        if abs(b - 1.0) < eps:
            return D / np.power(1.0 + D * v, 2)
        return D * np.power(np.maximum(1.0 + b * D * v, eps), -(1.0 / b + 1.0))

    t2_lp, t2p_lp = float(-T(SP - LP)), float(Tp(SP - LP))
    t3_hp, t3p_hp = float(T(HP - SP)), float(Tp(HP - SP))
    y = np.empty_like(x, dtype=np.float64)
    m1 = x < LP
    m2 = (x >= LP) & (x < SP)
    m3 = (x >= SP) & (x < HP)
    m4 = x >= HP
    y[m1] = t2p_lp * (x[m1] - LP) + t2_lp
    y[m2] = -T(SP - x[m2])
    y[m3] = T(x[m3] - SP)
    y[m4] = t3p_hp * (x[m4] - HP) + t3_hp
    y0 = t2p_lp * (0.0 - LP) + t2_lp
    y1 = t3p_hp * (1.0 - HP) + t3_hp
    if abs(y1 - y0) < eps:
        return x
    return (y - y0) / (y1 - y0)


def curve(p: StretchParams, size: int = LUT_SIZE) -> np.ndarray:
    """LUT float32 [0,1] (size points) de la méthode choisie (hors auto)."""
    x = np.linspace(0.0, 1.0, size)
    if p.method == "asinh":
        f = max(float(p.asinh_factor), 1e-3)
        y = np.arcsinh(x * f) / np.arcsinh(f)
    elif p.method == "ghs":
        y = _ghs_curve(x, p.ghs_D, p.ghs_b, p.ghs_SP, p.ghs_LP, p.ghs_HP)
    else:
        y = np.power(x, max(float(p.gamma), 1e-3))
    return np.clip(y, 0.0, 1.0).astype(np.float32)


# ── Auto : arcsinh à couleurs préservées ─────────────────────────────────
def _beta_for(x: float, t: float) -> float:
    """β tel que asinh(β x)/asinh(β) = t (bissection en échelle log)."""
    if not (x > 0) or x >= t:
        return 1e-3
    a, b = 1e-3, 1e8
    for _ in range(70):
        c = (a * b) ** 0.5
        if np.arcsinh(c * x) / np.arcsinh(c) < t:
            a = c
        else:
            b = c
    return (a * b) ** 0.5


def auto_params(rgb: np.ndarray, target: float) -> dict:
    """Noir par canal, blanc et β mesurés sur l'image (sous-échantillons)."""
    s = rgb[::4, ::4].reshape(-1, 3).astype(np.float32)
    med = np.median(s, axis=0)
    mad = np.median(np.abs(s - med), axis=0)
    sigma = float(1.4826 * mad.mean())
    c0 = med + AUTO_SHADOWS * sigma                    # noir de chaque canal
    # blanc : quantile haut de la luminance, sur un échantillon plus dense
    lum = (rgb[::2, ::2].reshape(-1, 3) - c0).mean(axis=1)
    white = max(float(np.quantile(lum, 0.99995)), -AUTO_SHADOWS * sigma * 4, 1e-12)
    bg = -AUTO_SHADOWS * sigma                         # fond au-dessus du noir
    t = float(min(0.5, max(0.02, target)))
    return {"c0": c0, "white": white, "beta": _beta_for(bg / white, t)}


def _auto_f32(rgb: np.ndarray, p: StretchParams, ref: np.ndarray | None = None) -> np.ndarray:
    """Passes pleine image en OpenCV (les réductions numpy sur l'axe des
    canaux coûtent ~100 ms chacune en 1080p). `ref` : image d'où tirer les
    statistiques (voir stretch_f32)."""
    a = auto_params(rgb if ref is None else ref, p.auto_target)
    beta, inv_w = a["beta"], 1.0 / a["white"]
    M = np.zeros((3, 4), np.float32)
    M[[0, 1, 2], [0, 1, 2]] = inv_w
    M[:, 3] = -a["c0"] * inv_w
    x = cv2.max(cv2.transform(np.ascontiguousarray(rgb, dtype=np.float32), M), 0.0)
    I = cv2.transform(x, np.full((1, 3), 1.0 / 3.0, np.float32))      # luminance (H, W)
    # f(I)/I par LUT sur [0, 1] (limite β/asinh(β) en 0) ; I > 1 : calcul direct
    xs = np.linspace(0.0, 1.0, LUT_SIZE_F, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        g = np.where(xs > 0, np.arcsinh(beta * xs) / np.arcsinh(beta) / xs, beta / np.arcsinh(beta))
    g = g.astype(np.float32)
    idx = cv2.min(I, 1.0) * np.float32(LUT_SIZE_F - 1)
    k = g[idx.astype(np.int32)]
    hi = I > 1.0
    if hi.any():
        Ih = I[hi]
        k[hi] = (np.arcsinh(beta * Ih) / np.arcsinh(beta) / Ih).astype(np.float32)
    x = cv2.multiply(x, cv2.merge([k, k, k]))
    c0_, c1_, c2_ = cv2.split(x)
    m = cv2.max(cv2.max(c0_, c1_), c2_)
    if float(m.max()) > 1.0:                           # teinte gardée au plafond
        r = cv2.min(1.0 / cv2.max(m, 1e-12), 1.0)
        x = cv2.multiply(x, cv2.merge([r, r, r]))
    return x


# ── Application ──────────────────────────────────────────────────────────
def stretch_f32(rgb: np.ndarray, p: StretchParams | None = None,
                ref: np.ndarray | None = None) -> np.ndarray:
    """Image linéaire (échelle quelconque) → float32 [0, 1] étiré, même forme.
    `ref` (même échelle) : image d'où tirer noir/blanc/β — l'image AVANT
    débruitage, sinon le noir mesuré sur un fond lissé remonte et
    l'étirement ré-amplifie le grain restant (comme auto_stretch.js, qui
    mesure avant render_fx)."""
    p = p or StretchParams()
    if p.method == "auto" and rgb.ndim == 3 and rgb.shape[2] == 3:
        return _auto_f32(rgb, p, ref)
    src = rgb if ref is None else ref
    sample = src[::4, ::4] if src.ndim >= 2 and min(src.shape[:2]) >= 64 else src
    lo, hi = np.percentile(sample, (p.black_pct, p.white_pct))
    span = max(float(hi - lo), 1e-6)
    lut = curve(p, LUT_SIZE_F)
    idx = (rgb.astype(np.float32) - lo) * ((LUT_SIZE_F - 1) / span)
    np.clip(idx, 0, LUT_SIZE_F - 1, out=idx)
    return lut[idx.astype(np.intp)]


def to_u8(img: np.ndarray) -> np.ndarray:
    """float [0, 1] → uint8 arrondi."""
    return cv2.convertScaleAbs(img, alpha=255.0) if img.dtype == np.float32 else \
        np.clip(np.round(img * 255.0), 0, 255).astype(np.uint8)


def stretch_u8(rgb: np.ndarray, p: StretchParams | None = None) -> np.ndarray:
    """Image linéaire (échelle quelconque) → uint8 étiré, même forme."""
    p = p or StretchParams()
    if p.method == "auto" and rgb.ndim == 3 and rgb.shape[2] == 3:
        return to_u8(_auto_f32(rgb, p))
    sample = rgb[::4, ::4] if rgb.ndim >= 2 and min(rgb.shape[:2]) >= 64 else rgb
    lo, hi = np.percentile(sample, (p.black_pct, p.white_pct))
    span = max(float(hi - lo), 1e-6)
    lut8 = np.round(curve(p) * 255.0).astype(np.uint8)
    idx = (rgb.astype(np.float32) - lo) * ((LUT_SIZE - 1) / span)
    np.clip(idx, 0, LUT_SIZE - 1, out=idx)
    return lut8[idx.astype(np.intp)]


"""Couleur du Live Stack ciel profond (aperçu + PNG ; le FITS reste brut).

Trois étapes, dans cet ordre, autour de l'étirement (stretch.py) :

1. Retrait du gradient (option, stack linéaire) : image réduite en une
   grille de médianes de blocs (≈ 32 de large), polynôme 2D de degré 1 à 3
   ajusté par canal sur les blocs de fond. Les blocs d'étoiles ou d'objet
   sont écartés par itérations : résidu de luminance > 2 σ (ou < −3 σ :
   bords non couverts) → bloc retiré, nouvel ajustement. Le modèle est
   évalué sur une grille réduite puis agrandi (surface lisse) et soustrait ;
   le fond garde son niveau médian.
2. Fond neutre et balance des blancs (stack linéaire), comme l'étirement
   auto des pages Multicam (web/multicam/auto_stretch.js) : fond = médiane
   par canal, σ = 1,4826 × MAD ; gains en monde gris sur le signal (pixels
   > 10 σ au-dessus du fond sur les trois canaux et non saturés : étoiles et
   objet), rapportés au vert, appliqués autour du fond. Fond neutre : les
   trois fonds ramenés au même niveau. Les gains auto sont lissés d'un
   aperçu à l'autre.
3. Retrait du vert (option, image 8 bits étirée) : SCNR « neutre moyen »
   (G ≤ (R+B)/2) sur les moyennes locales (image ÷4 floutée), appliqué comme
   facteur doux, luminosité R+G+B rétablie — portage de removeGreen8. Un
   SCNR pixel par pixel remplacerait le vert, canal le moins bruité, par le
   bruit du rouge et du bleu.

Le RAW n'est jamais balancé (ColourGains n'agit que sur la sortie ISP) :
sans l'étape 2, le stack sort vert (2 sites G sur 4, meilleur rendement du
capteur dans le vert).
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from backend.processing.dso_fx import denoise_rgb, detail_rgb

GRID_W = 32          # blocs sur la largeur de la grille du gradient
EVAL_DIV = 8         # modèle évalué à 1/8 de la résolution puis agrandi
WB_SMOOTH = 0.5      # poids du nouvel aperçu dans le lissage des gains auto


@dataclass
class DsoColorParams:
    neutral_bg: bool = True      # fonds R, V, B au même niveau
    wb_auto: bool = True         # gains recalculés sur le signal à chaque aperçu
    wb_r: float = 1.0            # gains (auto : derniers mesurés ; sinon manuels)
    wb_b: float = 1.0
    scnr: bool = True            # retrait du vert (SCNR neutre moyen lissé)
    gradient: bool = False       # retrait du gradient de fond
    gradient_degree: int = 2     # 1 = plan, 2 = quadratique, 3 = cubique
    denoise: float = 0.0         # débruitage du fond, 0-1 (dso_fx, linéaire)
    detail: float = 0.0          # finesse des détails, 0-1 (dso_fx, après étirement)


def _robust(x: np.ndarray) -> tuple[float, float]:
    med = float(np.median(x))
    return med, 1.4826 * float(np.median(np.abs(x - med)))


# ── 1. Gradient ──────────────────────────────────────────────────────────
def _block_medians(rgb: np.ndarray) -> tuple[np.ndarray, int, int]:
    """Grille (gy, gx, 3) des médianes de blocs (sur une image ÷2)."""
    small = rgb[::2, ::2]
    h, w = small.shape[:2]
    gx = GRID_W
    gy = max(4, round(GRID_W * h / w))
    bh, bw = h // gy, w // gx
    blocks = small[:gy * bh, :gx * bw].reshape(gy, bh, gx, bw, 3)
    grid = np.median(blocks.transpose(0, 2, 1, 3, 4).reshape(gy, gx, bh * bw, 3), axis=2)
    return grid.astype(np.float64), gy, gx


def _basis(u: np.ndarray, v: np.ndarray, deg: int) -> np.ndarray:
    return np.stack([u ** i * v ** j for i in range(deg + 1) for j in range(deg + 1 - i)], axis=-1)


def gradient_model(rgb: np.ndarray, degree: int = 2) -> tuple[np.ndarray, dict]:
    """Modèle de fond (H, W, 3) float32, centré sur la médiane de chaque
    canal (moyenne nulle sur le fond : à soustraire tel quel), et infos."""
    h, w = rgb.shape[:2]
    deg = int(min(3, max(1, degree)))
    grid, gy, gx = _block_medians(rgb)
    v, u = np.meshgrid((np.arange(gy) + 0.5) / gy - 0.5, (np.arange(gx) + 0.5) / gx - 0.5, indexing="ij")
    A = _basis(u.ravel(), v.ravel(), deg)
    Y = grid.reshape(-1, 3)
    lum = Y.mean(axis=1)
    keep = np.ones(len(lum), dtype=bool)
    for _ in range(5):
        if keep.sum() < 3 * A.shape[1]:
            break
        coef_l, *_ = np.linalg.lstsq(A[keep], lum[keep], rcond=None)
        res = lum - A @ coef_l
        _, s = _robust(res[keep])
        s = max(s, 1e-12)
        new = (res < 2.0 * s) & (res > -3.0 * s)
        if np.array_equal(new, keep):
            break
        keep = new
    if keep.sum() < 3 * A.shape[1]:
        return np.zeros_like(rgb, dtype=np.float32), {"ignored": True, "kept": int(keep.sum())}
    coef, *_ = np.linalg.lstsq(A[keep], Y[keep], rcond=None)        # (termes, 3)
    eh, ew = max(2, h // EVAL_DIV), max(2, w // EVAL_DIV)
    ve, ue = np.meshgrid((np.arange(eh) + 0.5) / eh - 0.5, (np.arange(ew) + 0.5) / ew - 0.5, indexing="ij")
    low = (_basis(ue, ve, deg) @ coef).astype(np.float32)          # (eh, ew, 3)
    low -= np.median(A[keep] @ coef, axis=0).astype(np.float32)   # fond gardé à son niveau médian
    model = cv2.resize(low, (w, h), interpolation=cv2.INTER_LINEAR)
    bg = np.median(Y[keep], axis=0)
    amp = (low.max(axis=(0, 1)) - low.min(axis=(0, 1))) / np.maximum(bg, 1e-12)
    return model, {"degree": deg, "kept": int(keep.sum()), "blocks": int(len(keep)),
                   "amplitude_pct": [round(float(a) * 100, 1) for a in amp]}


# ── 2. Fond neutre + balance ─────────────────────────────────────────────
def measure(rgb: np.ndarray, step: int = 4) -> dict:
    """Fond, σ par canal et gains monde gris sur le signal (None si trop
    peu de pixels de signal), sur un pixel sur `step` dans chaque sens."""
    s = rgb[::step, ::step].reshape(-1, 3).astype(np.float32)
    st = [_robust(s[:, c]) for c in range(3)]
    med = np.array([m for m, _ in st], dtype=np.float32)
    sig = np.array([max(x, 1e-12) for _, x in st], dtype=np.float32)
    d = s - med
    sat = s.max(axis=1) > 0.9 * float(s.max())
    m = (d > 10.0 * sig).all(axis=1) & ~sat
    gains = None
    if int(m.sum()) > 100:
        sm = d[m].sum(axis=0)
        if sm[0] > 0 and sm[2] > 0:
            gains = tuple(float(min(4.0, max(0.25, x))) for x in (sm[1] / sm[0], sm[1] / sm[2]))
    return {"med": med, "sigma": sig, "gains": gains, "signal_px": int(m.sum())}


# ── 3. Retrait du vert ───────────────────────────────────────────────────
def remove_green(img: np.ndarray) -> np.ndarray:
    """SCNR neutre moyen lissé (voir removeGreen8) sur RGB étiré, uint8 ou
    float32 dans [0, 1] (même type en sortie). Facteurs calculés à ¼ de la
    résolution, agrandis, appliqués par OpenCV (≈ 4× plus rapide que numpy
    sur le Pi pour les passes pleine image)."""
    is_u8 = img.dtype == np.uint8
    vmax = 255.0 if is_u8 else 1.0
    eps = 1e-3 * vmax / 255.0
    h, w = img.shape[:2]
    sw, sh = max(1, -(-w // 4)), max(1, -(-h // 4))
    small = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
    small = cv2.blur(small, (3, 3), borderType=cv2.BORDER_REPLICATE)
    r, g, b = small[..., 0], small[..., 1], small[..., 2]
    f = np.where(g > eps, np.minimum(1.0, (r + b) / (2.0 * np.maximum(g, eps))), 1.0)
    if float(f.min()) >= 0.999:
        return img
    den = r + f * g + b
    l = np.where(den > eps, (r + g + b) / np.maximum(den, eps), 1.0)   # luminosité rétablie
    fac = cv2.resize(np.dstack([l, f * l, l]).astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
    out = cv2.multiply(img, fac, dtype=cv2.CV_32F)
    c0, c1, c2 = cv2.split(out)
    k = cv2.min(vmax / cv2.max(cv2.max(cv2.max(c0, c1), c2), 1e-6), 1.0)   # teinte conservée
    out = cv2.multiply(out, cv2.merge([k, k, k]))
    return cv2.convertScaleAbs(out) if is_u8 else out


# ── Chaîne ───────────────────────────────────────────────────────────────
class DsoColor:
    """Réglages + état (gains auto lissés) de la couleur d'un Live Stack."""

    def __init__(self) -> None:
        self.params = DsoColorParams()
        self.last_info: dict = {}
        self._gains: tuple[float, float] | None = None

    def reset(self) -> None:
        """Nouveau stack : le lissage des gains repart de zéro."""
        self._gains = None

    def update(self, **kw) -> None:
        p = self.params
        for k, v in kw.items():
            if v is not None and hasattr(p, k):
                setattr(p, k, type(getattr(p, k))(v))
        if kw.get("wb_r") is not None or kw.get("wb_b") is not None:
            if kw.get("wb_auto") is None:
                p.wb_auto = False   # gain touché à la main → manuel
        p.gradient_degree = int(min(3, max(1, p.gradient_degree)))
        p.denoise = float(min(1.0, max(0.0, p.denoise)))
        p.detail = float(min(1.0, max(0.0, p.detail)))
        p.wb_r = float(min(4.0, max(0.25, p.wb_r)))
        p.wb_b = float(min(4.0, max(0.25, p.wb_b)))

    def linear(self, rgb: np.ndarray) -> np.ndarray:
        """Stack linéaire → linéaire corrigé (gradient, fond, balance)."""
        p = self.params
        src = rgb if rgb.dtype == np.float32 else rgb.astype(np.float32)
        info: dict = {}
        model = None
        if p.gradient:
            model, info["gradient"] = gradient_model(src, p.gradient_degree)
        sub = src[::4, ::4] if model is None else src[::4, ::4] - model[::4, ::4]
        m = measure(sub, step=1)
        if p.wb_auto and m["gains"] is not None:
            g = m["gains"]
            if self._gains is not None:
                g = tuple(WB_SMOOTH * a + (1 - WB_SMOOTH) * b for a, b in zip(g, self._gains))
            self._gains = g
            p.wb_r, p.wb_b = round(g[0], 3), round(g[1], 3)
        gains = np.array([p.wb_r, 1.0, p.wb_b], dtype=np.float32)
        med = m["med"]
        target = np.full(3, float(med.mean()), np.float32) if p.neutral_bg else med
        # (v − fond)·gain + niveau visé, en une passe : out_c = gain_c·v + off_c
        M = np.zeros((3, 4), np.float32)
        M[[0, 1, 2], [0, 1, 2]] = gains
        M[:, 3] = target - med * gains
        out = cv2.transform(src if model is None else cv2.subtract(src, model), M)
        # Hautes lumières : un pixel saturé (blanc, les trois canaux au
        # plafond) deviendrait coloré après les gains (bleu ×1,3 → étoiles et
        # noyaux bleus). S'il y a un plateau de saturation dans chaque canal,
        # tous les canaux sont écrêtés au plafond le plus bas après gains.
        sat = self._saturation(src)
        if sat is not None:
            top = float(np.min((sat - med) * gains + target))
            np.minimum(out, top, out=out)
            info["clip"] = round(top, 6)
        info.update(background=[round(float(x), 6) for x in med], signal_px=m["signal_px"],
                    wb_measured=m["gains"] is not None)
        self.last_info = info
        return out

    @staticmethod
    def _saturation(src: np.ndarray, min_px: int = 10) -> np.ndarray | None:
        """Plafond de saturation par canal (98 % du max), ou None si aucun
        canal n'a de plateau (≥ min_px pixels du sous-échantillon au plafond) :
        une étoile simplement brillante n'est pas écrêtée."""
        s = src[::2, ::2].reshape(-1, 3)
        mx = s.max(axis=0)
        lvl = (0.98 * mx).astype(np.float32)
        if not all(int(np.count_nonzero(s[:, c] >= lvl[c])) >= min_px for c in range(3)):
            return None
        return lvl

    def key(self) -> tuple:
        """Réglages qui changent le rendu, sans les gains auto (mesurés à
        chaque rendu) : sert à savoir s'il faut refaire une image."""
        p = self.params
        gains = () if p.wb_auto else (p.wb_r, p.wb_b)
        return (p.neutral_bg, p.wb_auto, p.scnr, p.gradient, p.gradient_degree, p.denoise, p.detail) + gains

    def render(self, rgb: np.ndarray, stretch) -> np.ndarray:
        """Chaîne complète d'affichage, stack linéaire → RGB float [0, 1] :
        couleur linéaire, débruitage du fond, étirement (statistiques prises
        AVANT le débruitage), finesse des détails, retrait du vert."""
        from backend.processing.stretch import stretch_f32
        lin = self.linear(rgb)
        den = denoise_rgb(lin, self.params.denoise) if self.params.denoise > 0 else lin
        return self.finish(stretch_f32(den, stretch, ref=lin))

    def finish(self, img: np.ndarray) -> np.ndarray:
        """Après étirement (uint8 ou float [0, 1]) : finesse des détails
        (float seulement), puis retrait du vert."""
        if self.params.detail > 0 and img.dtype != np.uint8:
            img = detail_rgb(img, self.params.detail)
        return remove_green(img) if self.params.scnr else img

    def as_dict(self) -> dict:
        from dataclasses import asdict
        return {**asdict(self.params), "info": self.last_info}

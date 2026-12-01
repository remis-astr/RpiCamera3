"""
galaxy_filter.py — Filtre d'enhancement galactique multi-échelle
Deux étapes complémentaires :

  1. STAR REDUCTION  : ouverture morphologique (supprime les sources ponctuelles)
  2. ENHANCEMENT     : deux couches combinables
       a) Frangi structurel modifié → carte de réponse des structures galactiques
          → combinaison gamma (halos sombres) + contraste local guidé (détails)
       b) USM multi-échelle (Unsharp Masking) → accentue les détails internes
          (bras spiraux, gradient bulbe, stries de poussière)

Frangi structurel modifié vs version originale :
  - ksize Sobel proportionnel à sigma → dérivées 2ndes précises aux grandes échelles
  - Composante LoG (Laplacien Gaussien) en plus du Frangi vessel :
      · Frangi vessel : structures allongées (bras spiraux, galaxie tranche)
      · LoG            : structures circulaires/ovales (halos, bulbe)
  - Normalisation robuste (percentile 95) → résistant aux étoiles/noyaux brillants
  - Accumulation pondérée par échelle (somme, pas max) → préserve l'info multi-échelle
  - Enhancement combiné : gamma (amplification halos sombres) +
                          contraste structurel local (révèle les détails fins)

Galaxy types et plages sigma par défaut :
    0 = Elliptique   : sigma 15–80 px  (larges structures, halo)  → 20% vessel / 80% LoG
    1 = Spirale      : sigma  5–30 px  (bras spiraux + bulbe)     → 65% vessel / 35% LoG
    2 = Par la tranche: sigma  3–20 px (structures fines, linéaires)→ 85% vessel / 15% LoG
"""

import cv2
import numpy as np

try:
    from backend.halide import bindings as _HALIDE
except Exception:
    _HALIDE = None

# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------
GALAXY_PRESETS = [
    {
        'name':           'Elliptique',
        'galaxy_type':    0,
        'star_reduction': 0.70,
        'star_kernel':    9,
        'sigma_min':      15.0,
        'sigma_max':      80.0,
        'enhancement':    1.5,
        'usm_strength':   0.5,
        'n_scales':       4,
    },
    {
        'name':           'Spirale',
        'galaxy_type':    1,
        'star_reduction': 0.65,
        'star_kernel':    7,
        'sigma_min':      5.0,
        'sigma_max':      30.0,
        'enhancement':    2.0,
        'usm_strength':   1.0,
        'n_scales':       4,
    },
    {
        'name':           'Tranche',
        'galaxy_type':    2,
        'star_reduction': 0.80,
        'star_kernel':    5,
        'sigma_min':      3.0,
        'sigma_max':      20.0,
        'enhancement':    2.5,
        'usm_strength':   1.5,
        'n_scales':       4,
    },
]


class GalaxyEnhancer:
    """
    Filtre d'enhancement galactique.

    Utilisation minimale :
        ge = GalaxyEnhancer()
        ge.enabled = True
        ge.apply_preset(1)        # Spirale
        result_bgr = ge.process(img_bgr)

    Paramètres exposés (sliders UI) :
        galaxy_type    int    0=Elliptique, 1=Spirale, 2=Par la tranche
        star_reduction float  0=aucune réduction, 1=maximale (blend morpho open)
        star_kernel    int    Rayon kernel morpho (px, 3-15) — taille max des étoiles
        sigma_min      float  Echelle Frangi/USM minimum (px)
        sigma_max      float  Echelle Frangi/USM maximum (px)
        enhancement    float  Boost Frangi structurel (0=off, 0.5-3.0)
        usm_strength   float  Boost USM multi-échelle pour détails internes (0=off, 0.5-3.0)
        n_scales       int    Nombre d'échelles (2-6, compromis qualité/vitesse)
    """

    def __init__(self):
        self.enabled        = False
        self.galaxy_type    = 1
        self.star_reduction = 0.65
        self.star_kernel    = 7
        self.sigma_min      = 5.0
        self.sigma_max      = 30.0
        self.enhancement    = 2.0
        self.usm_strength   = 1.0
        self.n_scales       = 4
        self._morph_kernel  = None   # cache kernel morpho

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def configure(self, **kwargs):
        """Met à jour un ou plusieurs paramètres."""
        for k, v in kwargs.items():
            if hasattr(self, k):
                setattr(self, k, v)
        self._morph_kernel = None

    def apply_preset(self, idx: int):
        """Applique un preset prédéfini (0-2)."""
        if 0 <= idx < len(GALAXY_PRESETS):
            p = GALAXY_PRESETS[idx]
            for k, v in p.items():
                if k != 'name' and hasattr(self, k):
                    setattr(self, k, v)
            self._morph_kernel = None

    # ------------------------------------------------------------------
    # Flou gaussien rapide (pyramide pour les grands sigmas)
    # ------------------------------------------------------------------

    @staticmethod
    def _blur(img, sigma):
        """GaussianBlur avec raccourci pyramidal pour les grands sigmas.

        Le coût de cv2.GaussianBlur croît avec le noyau (ksize = 6σ+1, séparable
        mais O(ksize) par pixel/axe) : à σ=80 le noyau fait 481 px et une seule
        passe prend ~1 s en 1080p. Or un flou à grand σ ne garde que la
        structure basse fréquence → on peut sous-échantillonner d'un facteur f,
        flouter à σ/f (noyau f× plus petit, f²× moins de pixels ≈ f³× moins de
        travail) puis ré-agrandir : résultat visuellement identique pour les
        échelles larges, qui sont précisément celles où ce chemin se déclenche.

        Seuil : σ ≤ 8 px → flou exact (petites échelles, détails à préserver).
        """
        ksize = max(3, int(6.0 * sigma + 1.0) | 1)
        # Facteur de décimation ~ σ/4, borné par les dimensions (σ ≤ 8 : exact)
        h, w = img.shape[:2]
        f = GalaxyEnhancer._decim(sigma, h, w)
        if f <= 1:
            return cv2.GaussianBlur(img, (ksize, ksize), sigma)
        small = cv2.resize(img, (w // f, h // f), interpolation=cv2.INTER_AREA)
        s_sigma = sigma / f
        s_ksize = max(3, int(6.0 * s_sigma + 1.0) | 1)
        small = cv2.GaussianBlur(small, (s_ksize, s_ksize), s_sigma)
        return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)

    # ------------------------------------------------------------------
    # Etape 1 : Star reduction
    # ------------------------------------------------------------------

    def _get_morph_kernel(self):
        if self._morph_kernel is None:
            k = max(3, int(self.star_kernel))
            if k % 2 == 0:
                k += 1
            self._morph_kernel = cv2.getStructuringElement(
                cv2.MORPH_ELLIPSE, (k, k))
        return self._morph_kernel

    def _star_reduce(self, L_f32: np.ndarray) -> np.ndarray:
        """
        Ouverture morphologique : supprime les sources < star_kernel px.
        La galaxie (bien plus grande que le kernel) est quasi intacte.
        Blend linéaire contrôlé par star_reduction (0=aucun effet, 1=maximal).
        """
        if self.star_reduction <= 0.0:
            return L_f32
        kernel   = self._get_morph_kernel()
        L_opened = cv2.morphologyEx(L_f32, cv2.MORPH_OPEN, kernel)
        alpha    = float(np.clip(self.star_reduction, 0.0, 1.0))
        return L_f32 * (1.0 - alpha) + L_opened * alpha

    # ------------------------------------------------------------------
    # Etape 2a : Frangi structurel modifié → carte de réponse
    # ------------------------------------------------------------------

    @staticmethod
    def _decim(sigma: float, h: int, w: int) -> int:
        """Facteur de réduction de _blur pour ce σ (1 = flou exact)."""
        if sigma <= 8.0:
            return 1
        f = max(1, int(sigma / 4.0))
        return min(f, max(1, min(h, w) // 8))

    def _scaled_blur(self, L_f32: np.ndarray, sigma: float):
        """Flou à σ calculé à la résolution réduite (comme _blur) SANS
        ré-agrandir : (image floutée réduite, σ à cette échelle, facteur).

        Les dérivées secondes doivent être prises ICI, pas sur l'image
        ré-agrandie : l'agrandissement bilinéaire est linéaire par morceaux,
        sa dérivée seconde est nulle partout sauf sur les plis tous les f px
        → quadrillage de période f (7 px à σ = 30) dans la réponse Frangi/LoG,
        puis dans l'image filtrée."""
        h, w = L_f32.shape[:2]
        f = self._decim(sigma, h, w)
        if f <= 1:
            return self._blur(L_f32, sigma), float(sigma), 1
        small = cv2.resize(L_f32, (w // f, h // f), interpolation=cv2.INTER_AREA)
        s_sigma = sigma / f
        s_ksize = max(3, int(6.0 * s_sigma + 1.0) | 1)
        return cv2.GaussianBlur(small, (s_ksize, s_ksize), s_sigma), s_sigma, f

    @staticmethod
    def _upscale(arrs, shape):
        """Ré-agrandit des cartes lisses (dérivées, réponses) à (h, w)."""
        h, w = shape[:2]
        return [a if a.shape[:2] == (h, w) else
                cv2.resize(a, (w, h), interpolation=cv2.INTER_LINEAR) for a in arrs]

    def _hessian_derivatives(self, L_f32: np.ndarray, sigma: float):
        """Dérivées 2ndes scale-normalisées (Lxx, Lyy, Lxy) via blur + Sobel.

        Aux grands σ, calculées sur l'image floutée réduite (voir
        _scaled_blur) puis agrandies : normalisées par σ², elles valent la
        même chose à toute échelle (σ²·∂² invariant si σ et les pixels sont
        réduits ensemble). ksize Sobel proportionnel à σ (3→5→7). Le gain
        propre au Sobel s'annule dans la réponse vessel (c au percentile).
        Le calcul valeurs propres + réponse qui suit est fusionné en Halide."""
        blurred, s_sig, _f = self._scaled_blur(L_f32, sigma)
        s2 = s_sig * s_sig
        ksize_d = max(3, min(int(2.0 * s_sig + 1.0) | 1, 7))
        Lxx = cv2.Sobel(blurred, cv2.CV_32F, 2, 0, ksize=ksize_d) * s2
        Lyy = cv2.Sobel(blurred, cv2.CV_32F, 0, 2, ksize=ksize_d) * s2
        Lxy = cv2.Sobel(blurred, cv2.CV_32F, 1, 1, ksize=ksize_d) * s2
        Lxx, Lyy, Lxy = self._upscale((Lxx, Lyy, Lxy), L_f32.shape)
        return (np.ascontiguousarray(Lxx, dtype=np.float32), np.ascontiguousarray(Lyy, dtype=np.float32),
                np.ascontiguousarray(Lxy, dtype=np.float32))

    @staticmethod
    def _robust_c(Lxx, Lyy, Lxy) -> float:
        """c = 0.5 × percentile95(S), S = √(λ1²+λ2²), sur un sous-échantillon
        (1 px sur 16) : le percentile est statistiquement identique mais ~16×
        moins cher, et il faut de toute façon S hors du kernel Halide (c est
        un scalaire global, pas fusionnable avec la passe élémentaire)."""
        sxx, syy, sxy = Lxx[::4, ::4], Lyy[::4, ::4], Lxy[::4, ::4]
        t = sxx + syy
        disc = np.sqrt(np.maximum((sxx - syy) ** 2 + 4.0 * sxy * sxy, 0.0))
        lam1 = (t - disc) * 0.5
        lam2 = (t + disc) * 0.5
        s = np.sqrt(lam1 ** 2 + lam2 ** 2)
        s_pos = s[s > 0]
        sref = float(np.percentile(s_pos, 95)) if s_pos.size else float(s.max() if s.size else 0.0)
        return 0.5 * sref if sref > 1e-10 else 1.0

    def _vessel_response_at_scale(self, Lxx, Lyy, Lxy, beta: float = 0.5) -> np.ndarray:
        """Frangi vessel pour structures brillantes allongées — valeurs propres
        + réponse en une passe Halide fusionnée (galaxy_vessel), repli numpy.

        c (normalisation robuste, percentile95 de S) résiste aux étoiles
        résiduelles et au noyau brillant. beta→0 : structures très allongées
        (tranche, bras fins) ; beta→1 : répond aussi aux blobs (elliptiques)."""
        c = self._robust_c(Lxx, Lyy, Lxy)
        if _HALIDE is not None:
            try:
                return _HALIDE.galaxy_vessel(Lxx, Lyy, Lxy, beta, c)
            except Exception:
                pass
        # Repli numpy (équivalent)
        t = Lxx + Lyy
        disc = np.sqrt(np.maximum((Lxx - Lyy) ** 2 + 4.0 * Lxy * Lxy, 0.0))
        lam1 = (t - disc) * 0.5
        lam2 = (t + disc) * 0.5
        mask = lam2 < 0
        Rb = np.where(mask, lam1 / (lam2 - 1e-8), 1.0)
        S = np.sqrt(lam1 ** 2 + lam2 ** 2)
        resp = np.where(mask,
                        np.exp(-Rb ** 2 / (2.0 * beta ** 2)) *
                        (1.0 - np.exp(-S ** 2 / (2.0 * c ** 2))), 0.0)
        return resp.astype(np.float32)

    def _log_response_at_scale(self, L_f32: np.ndarray, sigma: float) -> np.ndarray:
        """
        Réponse LoG (Laplacien de Gaussienne) scale-normalisée.

        Complémentaire au Frangi vessel : détecte les structures brillantes
        circulaires ou ovales que le filtre Frangi (conçu pour les tubes) manque :
          - Halos diffus des galaxies elliptiques
          - Bulbe central des spirales
          - Enveloppes ovales des lenticulaires

        LoG scale-normalisé < 0 pour structures brillantes sur fond sombre.
        On retient la partie négative (structures brillantes).

        Normalisation robuste : percentile 95 (résistant au noyau très brillant).
        """
        # LoG scale-normalisé : σ² × ∇²G (invariant d'échelle), pris sur
        # l'image floutée réduite aux grands σ (voir _scaled_blur)
        blurred, s_sig, _f = self._scaled_blur(L_f32, sigma)
        lap = cv2.Laplacian(blurred, cv2.CV_32F, ksize=3) * (s_sig ** 2)
        lap = self._upscale((lap,), L_f32.shape)[0]
        # Structures brillantes → LoG < 0 → prendre la partie négative
        resp = np.maximum(-lap, 0.0)
        # Normalisation robuste
        r_pos = resp[resp > 0]
        rref  = float(np.percentile(r_pos, 95)) if r_pos.size > 0 else float(resp.max())
        if rref > 1e-10:
            resp = np.minimum(resp / rref, 1.0)
        return resp.astype(np.float32)

    def _frangi_structural(self, L_f32: np.ndarray) -> np.ndarray:
        """
        Réponse structurelle galactique multi-échelle (Frangi modifié).

        Combine :
          - Frangi vessel (bras spiraux, disque, structures allongées)
          - LoG blob (halos diffus, bulbe, enveloppes elliptiques)

        Pondération vessel / LoG selon galaxy_type :
          0 Elliptique : 20% vessel + 80% LoG  → halo/enveloppe dominante
          1 Spirale    : 65% vessel + 35% LoG  → bras + bulbe
          2 Tranche    : 85% vessel + 15% LoG  → disque linéaire fin

        Accumulation pondérée par sigma (les grandes échelles ont plus de poids :
        les halos et bras larges sont les structures d'intérêt principal).
        La somme pondérée préserve l'information à toutes les échelles,
        contrairement au maximum qui écraserait les structures à échelles moyennes.
        """
        cfg = {0: (0.9, 0.20), 1: (0.6, 0.65), 2: (0.3, 0.85)}
        beta, w_vessel = cfg.get(int(self.galaxy_type), (0.6, 0.65))
        w_log = 1.0 - w_vessel

        sigma_min = max(1.0, float(self.sigma_min))
        sigma_max = max(sigma_min + 1.0, float(self.sigma_max))
        sigmas    = np.logspace(np.log10(sigma_min), np.log10(sigma_max),
                                max(2, int(self.n_scales)))

        vessel_acc = np.zeros_like(L_f32)
        log_acc    = np.zeros_like(L_f32)
        weight_sum = 0.0

        for sigma in sigmas:
            Lxx, Lyy, Lxy = self._hessian_derivatives(L_f32, sigma)
            r_v = self._vessel_response_at_scale(Lxx, Lyy, Lxy, beta)
            r_l = self._log_response_at_scale(L_f32, sigma)
            # Pondération croissante avec sigma :
            # les grandes échelles (halos, bras larges) sont plus importantes
            w_sigma     = sigma / sigma_max
            vessel_acc += w_sigma * r_v
            log_acc    += w_sigma * r_l
            weight_sum += w_sigma

        if weight_sum > 1e-10:
            vessel_acc /= weight_sum
            log_acc    /= weight_sum

        # Normaliser chaque composante séparément (dynamiques très différentes)
        for arr in (vessel_acc, log_acc):
            amax = float(arr.max())
            if amax > 1e-10:
                arr /= amax

        # Combinaison pondérée vessel + LoG
        response = w_vessel * vessel_acc + w_log * log_acc
        rmax = float(response.max())
        if rmax > 1e-10:
            response /= rmax
        return response

    # ------------------------------------------------------------------
    # Etape 2b : USM multi-échelle progressif
    # ------------------------------------------------------------------

    def _usm_multiscale(self, L_f32: np.ndarray) -> np.ndarray:
        """
        Unsharp Masking multi-échelle progressif (décomposition ondelettes à trous).

        À chaque niveau i, le signal lissé précédent est soustrait du niveau
        actuel → détail à l'échelle sigma_i. Ce résidu est ajouté à L_f32 avec
        un poids strength/n_scales. La somme de tous les niveaux = boost total.

        Avantage vs USM simple : les structures à TOUTES les échelles sont
        amplifiées (du fin détail aux larges structures), indépendamment.
        """
        strength  = float(np.clip(self.usm_strength, 0.0, 5.0))
        sigma_min = max(1.0, float(self.sigma_min))
        sigma_max = max(sigma_min + 1.0, float(self.sigma_max))
        n         = max(2, int(self.n_scales))
        sigmas    = np.logspace(np.log10(sigma_min), np.log10(sigma_max), n)
        weight    = strength / n

        result = L_f32.copy()
        prev   = L_f32.copy()
        for sigma in sigmas:
            smooth  = self._blur(prev, sigma)
            detail  = prev - smooth   # positif là où localement plus brillant
            result  = result + weight * detail
            prev    = smooth          # itération progressive : chaque niveau soustrait du précédent

        return np.clip(result, 0.0, 1.0)

    # ------------------------------------------------------------------
    # Etape 2c : Enhancement Frangi structurel (remplace le simple gamma)
    # ------------------------------------------------------------------

    def _structural_enhance(self, L: np.ndarray, response: np.ndarray,
                             boost: float) -> np.ndarray:
        """
        Enhancement structurel guidé par la réponse Frangi modifiée.

        Deux composantes combinées selon galaxy_type :

        [A] Gamma boost (amplification halos sombres) — inchangé vs original :
            L_gamma = L^(1/(1+boost×R))
            Très efficace pour révéler les halos diffus très sombres.
            Pour L=0.02, R=1, boost=2 : γ=1/3 → L_gamma = 0.27 (+13×)

        [B] Contraste structurel local (révèle les détails internes) :
            Fond local (grande échelle) = enveloppe lisse de la galaxie.
            Signal de structure = L - fond_local (transitions locales).
            L_local = clip(L + boost × 0.5 × R × signal_structure, 0, 1)
            → Amplifie bras spiraux, stries de poussière, asymétries
              là où Frangi/LoG répond, sans toucher le fond.

        Pondération A/B selon galaxy_type :
          0 Elliptique : 70% A + 30% B  → halo sombre est l'objectif principal
          1 Spirale    : 45% A + 55% B  → équilibre halo + détails bras
          2 Tranche    : 30% A + 70% B  → détails fins du disque prioritaires
        """
        # Composante A : gamma boost
        gamma_map = 1.0 / (1.0 + boost * response)
        L_gamma   = np.power(np.maximum(L, 1e-6), gamma_map)

        # Composante B : contraste structurel local
        # Fond local à grande échelle (enveloppe de la galaxie)
        sigma_bg  = max(1.0, float(self.sigma_max)) * 0.5
        L_bg      = self._blur(L, sigma_bg)
        # Écart local à l'enveloppe : > 0 pour bras/détails, < 0 pour lacunes
        L_struct  = L - L_bg
        L_local   = np.clip(L + boost * 0.5 * response * L_struct, 0.0, 1.0)

        # Pondération selon type de galaxie
        mix_a = {0: 0.70, 1: 0.45, 2: 0.30}.get(int(self.galaxy_type), 0.45)
        mix_b = 1.0 - mix_a

        return np.clip(mix_a * L_gamma + mix_b * L_local, 0.0, 1.0)

    # ------------------------------------------------------------------
    # Point d'entrée principal
    # ------------------------------------------------------------------

    def process(self, img_bgr: np.ndarray) -> np.ndarray:
        """
        Applique le filtre galaxy sur une image BGR uint8.

        Pipeline :
          1. BGR → LAB (isoler la luminance)
          2. Star reduction (ouverture morphologique)
          3. [si usm_strength > 0]   USM multi-échelle → accentue détails internes
          4. [si enhancement > 0]    Frangi structurel modifié → carte combinée
                                     vessel (bras) + LoG (halo/bulbe)
                                     → enhancement combiné gamma + contraste local
          5. LAB → BGR (couleur originale inchangée)

        Args:
            img_bgr : np.ndarray (H, W, 3) BGR, uint8 ou float32 dans [0, 1]
        Returns:
            np.ndarray BGR, même type que l'entrée

        En float32, la luminance garde toute sa finesse : en uint8 (256
        niveaux), le gamma boost étire les halos faibles en marches visibles.
        """
        if not self.enabled:
            return img_bgr
        if img_bgr.ndim != 3 or img_bgr.shape[2] != 3:
            return img_bgr
        is_float = img_bgr.dtype != np.uint8

        # --- Séparation luminance / couleur ---
        # LAB float32 : L dans [0, 100] ; LAB uint8 : L × 255/100
        if is_float:
            img_bgr = np.clip(img_bgr.astype(np.float32, copy=False), 0.0, 1.0)
        lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
        l_scale = 100.0 if is_float else 255.0
        L_f = lab[:, :, 0].astype(np.float32) / l_scale

        # --- 1. Star reduction ---
        L = self._star_reduce(L_f)

        # --- 2. USM multi-échelle (détails internes) ---
        usm = float(np.clip(self.usm_strength, 0.0, 5.0))
        if usm > 0.0:
            L = self._usm_multiscale(L)

        # --- 3. Frangi structurel modifié → enhancement combiné ---
        boost = float(np.clip(self.enhancement, 0.0, 5.0))
        if boost > 0.0:
            response = self._frangi_structural(L)
            L = self._structural_enhance(L, response, boost)

        L = np.clip(L, 0.0, 1.0)

        # --- Recombinaison (canaux couleur A,B inchangés) ---
        lab_out          = lab.copy()
        if is_float:
            lab_out[:, :, 0] = L * 100.0
            return np.clip(cv2.cvtColor(lab_out, cv2.COLOR_LAB2BGR), 0.0, 1.0)
        lab_out[:, :, 0] = (L * 255.0).astype(np.uint8)
        return cv2.cvtColor(lab_out, cv2.COLOR_LAB2BGR)

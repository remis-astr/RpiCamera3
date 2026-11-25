"""Configuration Live Stack — sous-ensemble ciblé de la StackingConfig de
Rpicamera2, réduit aux champs réellement lus par l'aligneur et le stacker
portés. On n'embarque PAS les dizaines d'options ISP/PNG/GHS/DNG de l'ancien
monolithe : le stretch et la sauvegarde sont des étages séparés dans
Rpicamera3 (voir backend/processing/ à venir), pas des attributs de la
config de stacking.
"""
from __future__ import annotations

from dataclasses import dataclass, field


class AlignmentMode:
    NONE = "none"            # images empilées telles quelles
    TRANSLATION = "translation"
    ROTATION = "rotation"    # recommandé (Hough + RANSAC, fallback astroalign)
    AFFINE = "affine"


@dataclass
class QualityConfig:
    # Détection d'étoiles
    star_detection_sigma: float = 5.0   # seuil σ au-dessus du fond
    min_star_separation: int = 10       # distance min entre étoiles (px)
    min_stars: int = 10                 # minimum pour tenter l'alignement (0 = min technique)
    # Garde-fous anti-transformation aberrante
    max_drift: float = 50.0             # px : saut max entre deux images acceptées
    max_rotation: float = 5.0           # degrés
    min_scale: float = 0.95
    max_scale: float = 1.05
    min_inliers_ratio: float = 0.5


@dataclass
class LiveStackConfig:
    alignment_mode: str = AlignmentMode.ROTATION
    quality: QualityConfig = field(default_factory=QualityConfig)
    max_stars_alignment: int = 50
    # Canvas élargi : fraction ajoutée de chaque côté pour ne pas perdre les
    # bords des frames décalées (0.0 = taille fixe, bords noirs si drift).
    canvas_margin_frac: float = 0.0
    # Empilement
    stacking_method: str = "mean"       # 'mean', 'kappa_sigma', 'winsorized'
    stacking_kappa: float = 2.5
    # Compteurs/stats remplis à l'exécution (le stacker porté les écrit)
    num_stacked: int = 0
    noise_level: float = 0.0

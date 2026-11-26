"""Registre déclaratif des capteurs supportés.

Abstraction multi-capteur reprise du modèle Multicam/MiniCam : pas une
classe Python par capteur, un dict de profils (dataclasses figées) que
`CameraController` lit pour configurer picamera2. Ajouter un capteur =
ajouter une entrée ici, pas un nouveau chemin de code.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RawMode(object):
    """Un mode de lecture capteur sélectionnable (dimensionne à la fois le
    flux RAW capturé et le flux ISP "main" de preview — les deux miroitent
    toujours le même cadrage).

    `bayer` est la phase de Bayer réelle en sortie ("RGGB"/"BGGR"/"GRBG"/
    "GBRG", convention pixel en haut à gauche) — distincte de `format` (qui
    n'encode que la profondeur de bits/empaquetage pour picamera2). Ce champ
    n'affecte que le débayérisation manuelle de l'appli (FITS, lucky stack
    RAW) ; le flux ISP/JPEG utilise le vrai pattern matériel quel que soit
    ce qui est déclaré ici.
    """
    name: str
    size: tuple[int, int]
    format: str
    binned: bool
    bayer: str = "RGGB"
    # Recadrage logiciel centré appliqué après capture, pour les capteurs
    # sans mécanisme de crop matériel en largeur. None = pas de recadrage.
    crop_width: int | None = None
    # Fenêtre de crop matérielle du capteur, déplaçable sur toute la matrice
    # (SensorProfile.crop_ctrl_ids) : cadence plus haute qu'en plein champ.
    sensor_crop: bool = False
    # Fenêtre crop de taille libre (SensorProfile.roi_ctrl_ids) : `size` n'est
    # que la taille par défaut, la taille courante vit dans CameraController.
    roi: bool = False

    @property
    def delivered_size(self) -> tuple[int, int]:
        return (self.crop_width or self.size[0], self.size[1])


@dataclass(frozen=True)
class CropTiming(object):
    """De quoi estimer la cadence maximale d'un crop matériel : durée de
    ligne = HMAX / horloge, trame = (hauteur + blanking) lignes. Le HMAX plein
    champ dépend du débit CSI (link-frequency du dtoverlay) ; la lecture
    rapide le réduit en proportion de la largeur, jusqu'au plancher."""
    clock_hz: float
    hmax: int
    hmax_floor: int
    vblank_lines: int
    full_width: int
    full_vmax: int

    def fps(self, size: tuple[int, int], crop: bool, fast: bool = False) -> float:
        hmax = self.hmax
        if crop and fast:
            hmax = max(self.hmax_floor, -(-self.hmax * size[0] // self.full_width))
        vmax = size[1] + self.vblank_lines if crop else self.full_vmax
        return self.clock_hz / (hmax * vmax)


@dataclass(frozen=True)
class SensorProfile(object):
    """Caractéristiques qui diffèrent d'un capteur à l'autre."""
    name: str
    raw_modes: list[RawMode]
    raw_size: tuple[int, int]
    raw_format: str
    gain_max: float
    # Overlay dtoverlay (sans le préfixe "dtoverlay=") chargeant le driver
    # noyau de ce capteur — ne prend effet qu'après reboot complet.
    dtoverlay: str
    default_noise_reduction: int = 1
    # Niveau de noir 16 bits, valeur de repli (le flux RAW transmet la
    # valeur réelle image par image via les métadonnées libcamera quand
    # disponible).
    black_level: int = 0
    # Contrôles V4L2 (X, Y) du driver qui décalent la fenêtre des modes
    # sensor_crop depuis le centre de la matrice, en pixels natifs.
    # None = fenêtre fixe, centrée.
    crop_ctrl_ids: tuple[int, int] | None = None
    # Contrôles V4L2 (largeur, hauteur) de la fenêtre du mode roi, bornes et
    # pas d'alignement imposés par le driver. Une nouvelle taille n'est vue
    # de libcamera qu'après réouverture complète de la caméra.
    roi_ctrl_ids: tuple[int, int] | None = None
    roi_min: tuple[int, int] = (256, 128)
    roi_step: tuple[int, int] = (16, 4)
    # Contrôle V4L2 de la lecture rapide des crops (expérimental).
    crop_fast_ctrl_id: int | None = None
    crop_timing: CropTiming | None = None
    # Gain de conversion haut (HCG) : contrôle V4L2, facteur de sensibilité
    # par rapport au LCG au même gain analogique, et gain effectif (équivalent
    # LCG) à partir duquel il est activé. Le gain de l'appli est ce gain
    # effectif : analogique = effectif / facteur en HCG. libcamera ignore le HCG.
    hcg_ctrl_id: int | None = None
    hcg_factor: float = 1.0
    hcg_threshold: float | None = None
    # e-/ADU (ADC `bits`, pixel natif) au gain effectif 1 : e-/ADU ≈ e_per_adu / gain
    # dans les deux modes (mesuré). Pour l'en-tête FITS EGAIN. None = inconnu.
    e_per_adu: float | None = None
    # ClearHDR (double lecture HG/LG fusionnée sur le capteur, sortie 16 bits
    # linéaire) : contrôle V4L2 (WIDE_DYNAMIC_RANGE), gain analogique max en
    # HDR, et ADU16 HDR par ADU16 du mode normal à électrons égaux (pente).
    wdr_ctrl_id: int | None = None
    hdr_gain_max: float = 1.0
    hdr_adu_ratio: float = 1.0

    def get_raw_mode(self, name: str) -> RawMode:
        for m in self.raw_modes:
            if m.name == name:
                return m
        raise ValueError(f"mode raw inconnu: {name!r} (attendu: {[m.name for m in self.raw_modes]})")


# Capteur principal de Rpicamera3 (RPi 5 + libcamera-imx585 de will12753).
# Plein champ (binning 2×2 ou natif) + les 5 crops matériels de notre driver
# DKMS (/usr/src/imx585-0.0.1), pour la cadence en planétaire. La fenêtre
# des crops se déplace par les contrôles « Crop X/Y Offset » du driver
# (V4L2_CID_USER_IMX585_BASE + 10/11), appliqués au démarrage du flux.
# Le mode « roi » est une fenêtre de taille libre (contrôles ROI Width/Height,
# + 12/13) ; « Crop Fast Readout » (+ 14) réduit la durée de ligne des crops
# étroits. Ces trois contrôles manquent aux drivers d'avant le 2026-10-20 :
# le mode roi est alors masqué.
IMX585 = SensorProfile(
    name="imx585",
    raw_modes=[
        RawMode("1080p_bin", (1928, 1090), "SRGGB12_CSI2P", binned=True),
        RawMode("native", (3856, 2180), "SRGGB12_CSI2P", binned=False),
        RawMode("crop_2880x2160", (2880, 2160), "SRGGB12_CSI2P", binned=False, sensor_crop=True),
        RawMode("crop_1920x1080", (1920, 1080), "SRGGB12_CSI2P", binned=False, sensor_crop=True),
        RawMode("crop_1280x720", (1280, 720), "SRGGB12_CSI2P", binned=False, sensor_crop=True),
        RawMode("crop_800x600", (800, 600), "SRGGB12_CSI2P", binned=False, sensor_crop=True),
        RawMode("crop_640x480", (640, 480), "SRGGB12_CSI2P", binned=False, sensor_crop=True),
        RawMode("roi", (1024, 768), "SRGGB12_CSI2P", binned=False, sensor_crop=True, roi=True),
    ],
    raw_size=(3856, 2180),
    raw_format="SRGGB12_CSI2P",
    gain_max=64.0,
    dtoverlay="imx585",          # 4 voies (config.txt : dtoverlay=imx585)
    black_level=3200,
    crop_ctrl_ids=(0x0098290A, 0x0098290B),
    roi_ctrl_ids=(0x0098290C, 0x0098290D),
    crop_fast_ctrl_id=0x0098290E,
    # link-frequency 720 MHz (4 voies) : HMAX 660 en plein champ, 480 au plus
    # rapide (plancher de lecture : ≤ 420 signal faux, mesuré 2026-11-26) ;
    # trame plein champ 2250 lignes.
    crop_timing=CropTiming(clock_hz=74.25e6, hmax=660, hmax_floor=480,
                           vblank_lines=48, full_width=3856, full_vmax=2250),
    # Mesuré le 2026-10-20 (tools/measure_imx585_hcg.py) : HCG = ×5,85 ; au gain
    # analogique minimal du HCG (3,24, imposé par le driver), soit ×19 effectif,
    # bruit de lecture 1,0 e- contre ~3,5 e- en LCG à sensibilité égale.
    hcg_ctrl_id=0x00982906,
    hcg_factor=5.85,
    hcg_threshold=19.0,
    e_per_adu=9.6,
    # ClearHDR mesuré le 2026-10-20 (tools/test_imx585_hdr.py) : gain 1 →
    # 0,98 e- de bruit de lecture, ~25 ke-, 14,6 IL (normal 12,4) ; cadence ÷2 ;
    # le driver plafonne le gain à 24 dB (code 80) et coupe le HCG.
    wdr_ctrl_id=0x009A0915,
    hdr_gain_max=15.85,
    hdr_adu_ratio=1.51,
)

IMX678 = SensorProfile(
    name="imx678",
    raw_modes=[
        RawMode("1080p_bin", (1928, 1090), "SRGGB12_CSI2P", binned=True),
        RawMode("native", (3856, 2180), "SRGGB12_CSI2P", binned=False),
    ],
    raw_size=(3856, 2180),
    raw_format="SRGGB12_CSI2P",
    gain_max=64.0,
    dtoverlay="imx678,2lane",
    black_level=3200,
)

IMX662 = SensorProfile(
    name="imx662",
    raw_modes=[RawMode("1080p", (1936, 1100), "SRGGB12_CSI2P", binned=False)],
    raw_size=(1936, 1100),
    raw_format="SRGGB12_CSI2P",
    gain_max=64.0,
    dtoverlay="imx662,2lane",
    black_level=3200,
)

# Capteurs des unités MiniCam secondaires (Pi Zero 2 W côté guidage/finder),
# repris tels quels du registre Multicam pour rester compatibles avec
# l'infra M8S existante.
IMX327 = SensorProfile(
    name="imx327",
    raw_modes=[
        RawMode("1080p", (1920, 1080), "SRGGB12_CSI2P", binned=False),
        RawMode("720p", (1280, 720), "SRGGB12_CSI2P", binned=False),
        RawMode("540p", (1920, 540), "SRGGB12_CSI2P", binned=False, crop_width=960),
        RawMode("480p", (1920, 480), "SRGGB12_CSI2P", binned=False, crop_width=640),
    ],
    raw_size=(1920, 1080),
    raw_format="SRGGB12_CSI2P",
    gain_max=64.0,
    dtoverlay="imx290,clock-frequency=74250000",
    black_level=3840,
)

IMX462 = SensorProfile(
    name="imx462",
    raw_modes=IMX327.raw_modes,
    raw_size=(1920, 1080),
    raw_format="SRGGB12_CSI2P",
    gain_max=64.0,
    dtoverlay="imx462,clock-frequency=74250000",
    black_level=3840,
)

SENSOR_PROFILES: dict[str, SensorProfile] = {
    "imx585": IMX585,
    "imx678": IMX678,
    "imx662": IMX662,
    "imx327": IMX327,
    "imx462": IMX462,
}


def get_sensor_profile(name: str) -> SensorProfile:
    try:
        return SENSOR_PROFILES[name]
    except KeyError:
        raise ValueError(f"capteur inconnu: {name!r} (attendu: {list(SENSOR_PROFILES)})") from None


def bits_from_format(raw_format: str) -> int:
    if "16" in raw_format:
        return 16
    if "12" in raw_format:
        return 12
    if "10" in raw_format:
        return 10
    raise ValueError(f"format raw non supporté: {raw_format!r}")

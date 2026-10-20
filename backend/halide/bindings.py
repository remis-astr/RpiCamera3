"""Couche ctypes partagée vers jsk_halide.so.

Point d'entrée UNIQUE pour tous les appels Halide, quel que soit le mode —
le debayer, le scoring et le stacking sont transverses (plusieurs modes les
utilisent). Dupliquer ces signatures par mode est exactement ce qui a mené
au monolithe Rpicamera2 ; ce module les centralise. Les modules de mode
importent d'ici (ex. `from backend.halide import bindings as hb`).
"""
from __future__ import annotations

import ctypes
from pathlib import Path

import numpy as np

_SO_PATH = Path(__file__).resolve().parent / "jsk_halide.so"
_lib = ctypes.CDLL(str(_SO_PATH))

_P = ctypes.POINTER(ctypes.c_float)

_lib.lucky_score_sharpness_mc.restype = ctypes.c_int
_lib.lucky_score_sharpness_mc.argtypes = [
    ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
    ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
]

_lib.ncc_align.restype = ctypes.c_int
_lib.ncc_align.argtypes = [
    ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
    ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32), ctypes.c_int,
    ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int,
    ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
]

_lib.galaxy_vessel.restype = ctypes.c_int
_lib.galaxy_vessel.argtypes = [_P, _P, _P, ctypes.c_float, ctypes.c_float, _P,
                                ctypes.c_int, ctypes.c_int]

_lib.lucky_raw_preprocess.restype = ctypes.c_int
_lib.lucky_raw_preprocess.argtypes = [
    ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
    ctypes.c_int, ctypes.c_int,
    ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float,
]

_lib.lucky_debayer_f32.restype = ctypes.c_int
_lib.lucky_debayer_f32.argtypes = [
    ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float),
    ctypes.c_int, ctypes.c_int,
    ctypes.c_float, ctypes.c_float,
]

# Stacking incrémental RGB (Live Stack) — déjà compilés dans le .so.
_lib.ls_stack_mean_frame.restype = ctypes.c_int
_lib.ls_stack_mean_frame.argtypes = [_P, _P, _P, _P, _P, ctypes.c_int, ctypes.c_int]
_lib.ls_stack_kappa_frame.restype = ctypes.c_int
_lib.ls_stack_kappa_frame.argtypes = [
    _P, _P, _P, _P, ctypes.c_float, _P, _P, _P, ctypes.c_int, ctypes.c_int,
]


def ls_stack_mean_frame(stacked_p: np.ndarray, cnt: np.ndarray,
                         img_p: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Mise à jour incrémentale de moyenne RGB pondérée par pixel — 1 passe
    NEON. stacked_p/img_p : float32 (3,H,W) planaire ; cnt : float32 (H,W)
    compteur par pixel. Retourne (stacked_out, cnt_out)."""
    _, h, w = stacked_p.shape
    stacked_out = np.empty_like(stacked_p)
    cnt_out = np.empty_like(cnt)
    ret = _lib.ls_stack_mean_frame(
        stacked_p.ctypes.data_as(_P), cnt.ctypes.data_as(_P), img_p.ctypes.data_as(_P),
        stacked_out.ctypes.data_as(_P), cnt_out.ctypes.data_as(_P), w, h)
    if ret != 0:
        raise RuntimeError(f"ls_stack_mean_frame erreur: {ret}")
    return stacked_out, cnt_out


def ls_stack_kappa_frame(stacked_p: np.ndarray, cnt: np.ndarray, m2_p: np.ndarray,
                          img_p: np.ndarray, kappa: float):
    """Welford incrémental + rejet kappa-sigma RGB — 1 passe NEON fusionnée.
    m2_p : float32 (3,H,W) variance M2. Retourne (stacked_out, cnt_out, m2_out)."""
    _, h, w = stacked_p.shape
    stacked_out = np.empty_like(stacked_p)
    cnt_out = np.empty_like(cnt)
    m2_out = np.empty_like(m2_p)
    ret = _lib.ls_stack_kappa_frame(
        stacked_p.ctypes.data_as(_P), cnt.ctypes.data_as(_P), m2_p.ctypes.data_as(_P),
        img_p.ctypes.data_as(_P), ctypes.c_float(kappa),
        stacked_out.ctypes.data_as(_P), cnt_out.ctypes.data_as(_P), m2_out.ctypes.data_as(_P),
        w, h)
    if ret != 0:
        raise RuntimeError(f"ls_stack_kappa_frame erreur: {ret}")
    return stacked_out, cnt_out, m2_out


# JSK Live — accumulation RAW, fusion HDR par LUT, médiane 3×3.
_U16 = ctypes.POINTER(ctypes.c_uint16)
_U8 = ctypes.POINTER(ctypes.c_uint8)
_lib.jsk_accum.restype = ctypes.c_int
_lib.jsk_accum.argtypes = [_P, _U16, _U16, _P, ctypes.c_int, ctypes.c_int,
                           ctypes.c_float, ctypes.c_float, ctypes.c_float]
_lib.jsk_blend.restype = ctypes.c_int
_lib.jsk_blend.argtypes = [_P, _P, _P, ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_float]
_lib.jsk_tonemap.restype = ctypes.c_int
_lib.jsk_tonemap.argtypes = [_P, _U8, _U8, ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.c_float]
_lib.jsk_denoise_median3x3.restype = ctypes.c_int
_lib.jsk_denoise_median3x3.argtypes = [_U8, _U8, ctypes.c_int, ctypes.c_int]


def jsk_accum(acc: np.ndarray, frame: np.ndarray, old: np.ndarray | None,
              a: float, b: float, c: float) -> None:
    """acc ← acc·a + frame·b − old·c, en place (float32 / uint16 (H,W),
    C-contigus). old=None : c ignoré."""
    h, w = acc.shape
    if old is None:
        old, c = frame, 0.0
    ret = _lib.jsk_accum(acc.ctypes.data_as(_P), frame.ctypes.data_as(_U16), old.ctypes.data_as(_U16),
                         acc.ctypes.data_as(_P), w, h, float(a), float(b), float(c))
    if ret != 0:
        raise RuntimeError(f"jsk_accum erreur: {ret}")


def jsk_blend(x: np.ndarray, y: np.ndarray, a: float, b: float) -> None:
    """x ← x·a + y·b, en place (float32 (H,W) C-contigus)."""
    h, w = x.shape
    ret = _lib.jsk_blend(x.ctypes.data_as(_P), y.ctypes.data_as(_P), x.ctypes.data_as(_P),
                         w, h, float(a), float(b))
    if ret != 0:
        raise RuntimeError(f"jsk_blend erreur: {ret}")


def jsk_tonemap(acc: np.ndarray, lut: np.ndarray, scale: float, black: float) -> np.ndarray:
    """Bayer uint8 = lut[phase, clamp(acc·scale − black)] ; lut : (4, 65536)
    uint8 C-contigu, phase = (y&1)·2 + (x&1)."""
    h, w = acc.shape
    out = np.empty((h, w), dtype=np.uint8)
    ret = _lib.jsk_tonemap(acc.ctypes.data_as(_P), lut.ctypes.data_as(_U8), out.ctypes.data_as(_U8),
                           w, h, float(scale), float(black))
    if ret != 0:
        raise RuntimeError(f"jsk_tonemap erreur: {ret}")
    return out


def jsk_denoise_median3x3(image_rgb: np.ndarray) -> np.ndarray:
    """Médiane 3×3 Halide par canal sur RGB uint8 (H,W,3)."""
    import cv2

    h, w = image_rgb.shape[:2]
    out_p = np.empty((3, h, w), dtype=np.uint8)
    for c in range(3):
        ch = np.ascontiguousarray(image_rgb[:, :, c])
        ret = _lib.jsk_denoise_median3x3(ch.ctypes.data_as(_U8),
                                          out_p[c].ctypes.data_as(_U8), w, h)
        if ret != 0:
            raise RuntimeError(f"jsk_denoise_median3x3 canal {c}: {ret}")
    return cv2.merge([out_p[0], out_p[1], out_p[2]])


def galaxy_vessel(lxx: np.ndarray, lyy: np.ndarray, lxy: np.ndarray,
                   beta: float, c: float) -> np.ndarray:
    """Réponse Frangi vessel fusionnée (voir galaxy_vessel_pipeline.cpp).
    lxx/lyy/lxy : dérivées 2ndes scale-normalisées float32 (H,W). beta,
    c : paramètres Frangi. Retourne response float32 (H,W) ∈ [0,1)."""
    h, w = lxx.shape
    lxxc = np.ascontiguousarray(lxx, dtype=np.float32)
    lyyc = np.ascontiguousarray(lyy, dtype=np.float32)
    lxyc = np.ascontiguousarray(lxy, dtype=np.float32)
    out = np.empty((h, w), dtype=np.float32)
    ret = _lib.galaxy_vessel(
        lxxc.ctypes.data_as(_P), lyyc.ctypes.data_as(_P), lxyc.ctypes.data_as(_P),
        ctypes.c_float(float(beta)), ctypes.c_float(float(c)),
        out.ctypes.data_as(_P), w, h)
    if ret != 0:
        raise RuntimeError(f"galaxy_vessel erreur: {ret}")
    return out


def sharpness_mc(g1: np.ndarray, roi_x0: int = 0, roi_y0: int = 0,
                  roi_w: int | None = None, roi_h: int | None = None) -> float:
    """Score de netteté pyrDown+Laplacien masqué (voir lucky_score_pipeline.cpp
    method=4) sur un plan G1 float32 (H/2, W/2)."""
    h2, w2 = g1.shape
    roi_w = roi_w or w2
    roi_h = roi_h or h2
    g1c = np.ascontiguousarray(g1, dtype=np.float32)
    out = np.empty(1, dtype=np.float32)
    ret = _lib.lucky_score_sharpness_mc(
        g1c.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        w2, h2, roi_x0, roi_y0, roi_w, roi_h,
    )
    if ret != 0:
        raise RuntimeError(f"lucky_score_sharpness_mc erreur: {ret}")
    return float(out[0])


def ncc_align(ref: np.ndarray, frame: np.ndarray, ap_x: np.ndarray, ap_y: np.ndarray,
              patch_size: int, search_radius: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Alignement multi-points NCC (voir ncc_align_pipeline.cpp) entre `ref`
    et `frame` (float32, même forme) aux positions (ap_x, ap_y).

    Retourne (dx, dy, quality) — float32, un par AP, décalage frame→ref."""
    h, w = ref.shape
    n = len(ap_x)
    refc = np.ascontiguousarray(ref, dtype=np.float32)
    framec = np.ascontiguousarray(frame, dtype=np.float32)
    apx = np.ascontiguousarray(ap_x, dtype=np.int32)
    apy = np.ascontiguousarray(ap_y, dtype=np.int32)
    dx = np.empty(n, dtype=np.float32)
    dy = np.empty(n, dtype=np.float32)
    quality = np.empty(n, dtype=np.float32)
    ret = _lib.ncc_align(
        refc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        framec.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        apx.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        apy.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        n, patch_size, search_radius, w, h,
        dx.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        dy.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        quality.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
    )
    if ret != 0:
        raise RuntimeError(f"ncc_align erreur: {ret}")
    return dx, dy, quality


def raw_preprocess(raw_u16: np.ndarray, bl_r: float, bl_g1: float,
                    bl_g2: float, bl_b: float, bl_scale: float = 16.0) -> tuple[np.ndarray, np.ndarray]:
    """Soustraction BL per-canal + extraction G1 demi-résolution, fusionné
    en une passe Halide (voir lucky_raw_pipeline.cpp).

    Le tableau `raw_u16` n'est JAMAIS retouché ici — il reste dans
    l'échelle native de sa source, quelle qu'elle soit. Seul `bl_scale`
    convertit bl_r/g1/g2/b (donnés en ADU natif de la source) vers cette
    échelle :
    - 16.0 (défaut) : convention de notre capteur/picamera2 — les valeurs
      de `raw_u16` arrivent déjà pré-décalées MSB sur 16 bits (12-bit natif
      × 2^(16-12) = ×16), établie et validée par tout le reste du projet.
      NE PAS dériver ce facteur d'un "bit_depth" générique : cette
      pré-décalage est une propriété de la CAPTURE (picamera2 unpacked),
      pas de la profondeur ADC seule — un SER externe peut annoncer le
      même bit_depth sans être pré-décalé (voir ci-dessous).
    - 1.0 : source déjà en ADU natif, non pré-décalée (cas général d'un
      SER externe — ex. ZWO ASI224MC 8-bit, valeurs 0-255 directement).
      bl_r/g1/g2/b doivent alors être déjà dans cette échelle native.
    """
    h, w = raw_u16.shape
    raw_c = np.ascontiguousarray(raw_u16, dtype=np.uint16)
    bayer_out = np.empty((h, w), dtype=np.float32)
    g1_out = np.empty((h // 2, w // 2), dtype=np.float32)
    ret = _lib.lucky_raw_preprocess(
        raw_c.ctypes.data_as(ctypes.POINTER(ctypes.c_uint16)),
        bayer_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        g1_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        w, h,
        bl_r * bl_scale, bl_g1 * bl_scale, bl_g2 * bl_scale, bl_b * bl_scale,
    )
    if ret != 0:
        raise RuntimeError(f"lucky_raw_preprocess erreur: {ret}")
    return bayer_out, g1_out


def debayer_f32(bayer: np.ndarray, r_gain: float = 1.0, b_gain: float = 1.0) -> np.ndarray:
    """Débayérisation bilinéaire + gains AWB — bayer float32 (H,W) en
    espace CSI-2 ×16 → RGB float32 (H,W,3) [0,65535]."""
    h, w = bayer.shape
    bayer_c = np.ascontiguousarray(bayer, dtype=np.float32)
    out_planar = np.empty((3, h, w), dtype=np.float32)
    ret = _lib.lucky_debayer_f32(
        bayer_c.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out_planar.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        w, h, r_gain, b_gain,
    )
    if ret != 0:
        raise RuntimeError(f"lucky_debayer_f32 erreur: {ret}")
    return np.ascontiguousarray(out_planar.transpose(1, 2, 0))

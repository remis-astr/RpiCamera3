"""Date et heure incrustées dans les vidéos à regarder (MP4 JSK, Capture,
AllSky) : heure locale du Pi, en bas à gauche, texte blanc cerné de noir
(lisible sur ciel noir comme sur Lune). Jamais dans les SER/FITS : ce sont
des données à empiler, horodatées dans leurs propres métadonnées."""
from __future__ import annotations

import time

import cv2
import numpy as np

_FONT = cv2.FONT_HERSHEY_SIMPLEX


def stamp_text(unix_s: float | None = None) -> str:
    """« 29/11/2026 21:43:07 » en heure locale (maintenant si None)."""
    return time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(time.time() if unix_s is None else unix_s))


def draw_timestamp(img: np.ndarray, unix_s: float | None = None) -> np.ndarray:
    """Dessine l'horodatage en place sur une image (h, w, 3 ou 4) uint8 et la
    renvoie. Taille proportionnelle à la largeur (≈ 1/40 de la largeur en
    hauteur de texte), identique quel que soit l'ordre des canaux."""
    h, w = img.shape[:2]
    scale = max(0.4, w / 1600)
    thick = max(1, round(scale * 2))
    text = stamp_text(unix_s)
    (_, th), base = cv2.getTextSize(text, _FONT, scale, thick)
    margin = max(4, round(th * 0.6))
    org = (margin, h - margin - base)
    white = (255,) * img.shape[2] if img.ndim == 3 else 255
    black = (0,) * img.shape[2] if img.ndim == 3 else 0
    cv2.putText(img, text, org, _FONT, scale, black, thick + max(2, thick), cv2.LINE_AA)
    cv2.putText(img, text, org, _FONT, scale, white, thick, cv2.LINE_AA)
    return img

"""Enregistrement vidéo — H.264, MJPEG, YUV420, RAW→SER.

Pas d'équivalent chez Multicam (aucun enregistrement vidéo dans ce projet,
seulement stills + guidage) : à porter directement depuis l'ancien
Rpicamera2, notamment :
- le mode zoom/ROI capteur pour la cadence (jusqu'à ~220 fps en 640x480 sur
  l'IMX585 — voir sensors.py IMX585.raw_modes, à étendre avec des crops
  dédiés façon IMX477 si besoin d'intermédiaires),
- l'export RAW → SER (timestamps, compatible RegiStax/AutoStakkert!3/PIPP).

Rien d'implémenté encore.
"""

# Rpicamera3

Refonte complète de [Rpicamera2 — Halide](https://github.com/remis-astr/Rpicamera2---Halide),
qui avait accumulé 29 000 lignes dans un seul fichier Pygame après ajouts
successifs. Objectif : repartir sur un socle propre et modulaire, un mode
à la fois.

## Modes conservés

Lucky Stack, Live Stack, JSK Live, Galaxy, Collimation, MiniCam.
(Moon Mineral et Solar laissés de côté pour l'instant.)

## Capture de base

En plus des modes ci-dessus : Photo (still JPEG/PNG/FITS), Vidéo (H.264,
MJPEG, YUV420, RAW→SER), Timelapse, AllSky. Pas des "modes" de traitement
comme Lucky Stack et consorts — une couche d'acquisition transverse, dans
`backend/capture/` plutôt que `backend/modes/`. Deux sources différentes
selon la brique :
- **Photo + Timelapse** : Multicam a l'équivalent exact (`routes_capture.py`
  / `routes_photos.py` / `routes_timelapse.py`) — repris directement. Photo
  (PNG + FITS) déjà implémenté et testé sur IMX585 réel.
- **Vidéo + AllSky** : aucun équivalent chez Multicam (il ne fait que du
  still/guidage) — à porter depuis Rpicamera2 (`libastrostack/allsky.py`
  pour le contrôleur auto-gain AllSky ; le pipeline RAW→SER et les modes
  zoom/ROI haute cadence pour Vidéo). Pas encore implémenté.

## Décisions d'architecture

- **Backend** : FastAPI + uvicorn, un seul serveur. Modèle repris de
  [Multicam](https://github.com/remis-astr/Multicam) : un process, une API,
  servant à la fois la page HTML locale (écran tactile en navigateur
  kiosk, plein écran 1024×600) et l'accès distant — pas deux interfaces à
  maintenir, le mode distant reprend directement le modèle Multicam
  (même page, servie sur le réseau). Tranché : HTML partout, Pygame
  abandonné. Testé sur le vrai écran tactile du Pi 5 (preview live +
  slider de gain au dixième) avant de trancher — voir CSS `web/static/
  style.css` pensée pour tenir sans scroll en 1024×600 avec de grandes
  cibles tactiles. Les boutons GPIO physiques restent lus côté backend
  (gpiozero), indépendamment de l'UI — aucune latence ajoutée sur ce point.
- **Multi-capteur** : registre déclaratif (`backend/camera/sensors.py`),
  pas une classe par capteur — même modèle que Multicam. IMX585 par défaut,
  IMX678/662/327/462 pour les unités MiniCam distantes.
- **Compatibilité M8S-AstroCtrl** : `backend/api/routes_guide.py` expose le
  même contrat que Multicam (`GET /guide/frame` en HTTP brut + `/ws/control`
  WebSocket pour l'exposition/le gain) pour pouvoir remplacer Multicam dans
  l'infra [M8S-AstroCtrl](https://github.com/remis-astr/M8S-AstroCtrl) sans
  changement côté monture/guidage.
- **Halide** : conservé côté Pi (contrairement à Multicam, qui délègue à
  WebGPU navigateur) — voir `backend/halide/README.md`. Le lucky stack RAW
  reprendra l'algorithme d'alignement par grille de points de Multicam
  (supérieur au simple décalage global actuel) mais calculé en Halide sur
  le Pi plutôt qu'en WebGPU dans le navigateur.
- **Réglages fins** : gain et balance RVB réglables au dixième
  (`backend/api/routes_control.py`), pas au pas entier comme Rpicamera2.

## Structure

```
backend/
  config.py          # TOML config + état JSON, calqué sur Multicam
  camera/
    sensors.py        # registre déclaratif des capteurs
    controller.py      # wrapper picamera2 générique, piloté par profil
  api/
    app.py             # FastAPI, lifespan, middleware COOP/COEP
    routes_health.py
    routes_control.py  # réglages fins (gain, RVB au dixième)
    routes_guide.py     # contrat M8S : /guide/frame + /ws/control
    routes_raw_stream.py # /ws/raw, flux interactif pour l'UI
    routes_static.py
  modes/               # un sous-paquet par mode métier, vide pour l'instant
    lucky_stack/
    live_stack/
    jsk_live/
    galaxy/
    collimation/
    minicam/
  capture/             # acquisition de base, transverse aux modes
    fits_writer.py      # écriture FITS (repris de Multicam)
    video.py             # vide — à porter de Rpicamera2
    timelapse.py          # vide — pattern Multicam
    allsky.py              # vide — à porter de Rpicamera2
  halide/              # pipelines Halide, un par mode, portés au fur et à mesure
web/
  index.html, static/  # une seule UI HTML, locale = distante
start_rpicamera3.sh    # lancement local : backend + Chromium kiosk 1024x600
```

## Lancer en dev

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m backend
```

Sans caméra réelle ou avec un libcamera cassé, le serveur démarre quand
même (`camera_error` renvoyé par `/api/health`) — l'UI reste joignable.

## Pas encore fait

- Aucun mode métier (Lucky Stack, Live Stack, JSK, Galaxy, Collimation,
  MiniCam) n'est encore implémenté — socle posé, pipelines ensuite, un par
  un, en commençant par Lucky Stack RAW.
- Vidéo, Timelapse et AllSky scaffoldés mais vides (voir `backend/capture/`).
  Photo (PNG + FITS) implémenté et testé sur IMX585 réel.
- Lancement kiosk plein écran (`start_rpicamera3.sh`) écrit mais pas
  encore validé visuellement : environnement de dev multi-écran (labwc/
  Wayland + sortie HDMI secondaire) rend le test délicat à distance — à
  valider directement sur le terrain, en conditions réelles d'utilisation.
- Pas de déploiement overlay (`etc/`, systemd, réseau AP/station) — à
  reprendre de Multicam une fois le backend applicatif stabilisé.
- Évaluation noyau/OS (débit RAW12, driver IMX585 custom, latence temps
  réel pour le guidage) — en attente, non bloquante pour le développement
  applicatif.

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
  WebGPU navigateur) — voir `backend/halide/README.md`. Principe appliqué
  partout : **Halide/Multicam là où c'est mesuré gagnant, pas par principe.**
  Ex. Lucky Stack RAW aligne par grille de points façon Multicam, mais via
  `cv2.matchTemplate` (mesuré 2.5× plus rapide que le pipeline Halide maison
  à qualité égale) ; Galaxy accélère le flou par pyramide (algo) et fusionne
  le Frangi en Halide ; Collimation ne met pas de Halide (HoughCircles cv2
  déjà <1ms).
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
  modes/               # un sous-paquet par mode métier
    lucky_stack/        # ✅ moteur complet (score pyrDown + align NCC + stack)
    live_stack/         # ✅ align étoiles (porté Rpicamera2) + stack Halide
    jsk_live/           # ✅ HDR single-frame + débruitage (chemin Halide)
    galaxy/             # ✅ Frangi/LoG/USM, flou pyramidal + kernel Halide
    collimation/        # ✅ détection cercles Newton HoughCircles
    minicam/            # intégration (relais finder) + polar_align.py (✅ core)
  capture/             # acquisition de base, transverse aux modes
    fits_writer.py      # ✅ écriture FITS (repris de Multicam)
    ser.py               # ✅ lecture/écriture SER (rejeu vidéos planétaires)
    video.py             # vide — à porter de Rpicamera2
    timelapse.py          # vide — pattern Multicam
    allsky.py              # vide — à porter de Rpicamera2
  halide/              # pipelines Halide (build depuis sources, Makefile)
web/
  index.html, static/  # une seule UI HTML, locale = distante
deploy/                # overlay Pi : service systemd, AP WiFi, DHCP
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

## État des modes

Les 6 moteurs de calcul sont faits et validés (sur données réelles ou
synthétiques selon disponibilité) :

| Mode | État | Validation |
|---|---|---|
| Lucky Stack RAW | ✅ moteur complet | Jupiter réel : NCC > FFT (netteté + visuel), 1.1s/stack |
| Live Stack | ✅ moteur complet | champ d'étoiles synthétique : 40 étoiles nettes vs 313 floues |
| JSK Live | ✅ moteur complet | RAW12 réel : chemins Halide 32-61ms, ≈ numpy |
| Galaxy | ✅ moteur complet | synthétique : 9.4s→1.07s (8.8×), sortie identique |
| Collimation | ✅ moteur complet | round-trip d'échelle vérifié multi-résolution, <1ms |
| MiniCam | intégration + polar align core | relais testé vs M8S réel ; polar align exact |

## Pas encore fait

- **Interface web par mode** : seul le socle (preview + gain + panneau
  MiniCam) existe. Chaque moteur tourne en calcul pur, pas encore relié à
  une page web dédiée ni aux routes API de son mode. C'est le gros morceau
  restant : construire l'UI web (une page par mode) qui pilote ces moteurs.
- **Vidéo, Timelapse, AllSky** : scaffoldés mais vides (`backend/capture/`).
  Photo (PNG+FITS) et SER (lecture/écriture) faits et testés.
- **Polar Align** : cœur de calcul porté et validé ; manque l'UI web (l'ancienne
  était Pygame) et l'intégration plate-solving ASTAP qui fournit les captures.
- **Déploiement** : overlay AP/systemd/DHCP écrit (`deploy/`) mais pas appliqué
  ni testé sur le Pi de terrain. L'overlay réseau complet de Multicam
  (bascule auto AP/client, USB-gadget, relais nftables M8S) reste à reprendre
  si besoin.
- **Kiosk plein écran** (`start_rpicamera3.sh`) : écrit, pas validé
  visuellement (env de dev multi-écran) — à valider sur le terrain.
- **Évaluation noyau/OS** (débit RAW12, driver IMX585, latence guidage) —
  en attente, non bloquante.

## Note données de validation

Beaucoup de modes sont validés sur données synthétiques ou de rejeu (SER
Jupiter ZWO 8-bit, RAW12 de test), faute de vraies captures IMX585 sous le
ciel. La mécanique et les performances des pipelines sont prouvées ; un
passage sur de vraies cibles (planète 12-bit, galaxie, étoile défocalisée)
reste à faire quand des captures seront disponibles.

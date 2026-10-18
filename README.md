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
    galaxy/             # ✅ Frangi/LoG/USM + contrôleur post-traitement (Live/fichier)
    collimation/        # ✅ détection cercles Newton + contrôleur sur la preview
    minicam/            # relais finder + mise en station (polar_align, ASTAP, IMU)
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

Moteur = pipeline de calcul validé. UI = relié de bout en bout (contrôleur →
routes → page web dédiée pilotable).

| Mode | Moteur | UI bout-en-bout | Validation |
|---|---|---|---|
| Lucky Stack RAW | ✅ | ✅ | Jupiter réel via l'UI : rejeu SER 3749 frames → vraie image de Jupiter |
| Live Stack | ✅ (+ moteur Multicam DSO) | ✅ | 30 poses réelles M81 : 30/30 (15/30 avant correction de la dérive) |
| JSK Live | ✅ | ✅ | RAW12 réel : chemins Halide 32-61ms, ≈ numpy |
| Galaxy | ✅ | ✅ | via l'API : stack PNG 1080p filtré en 1.3 s, FITS 16-bit 0.4 s ; suivi du stack Live |
| Collimation | ✅ | ✅ | image Newton synthétique via l'UI : 4 cercles à ≤5 px, score cohérent ; preview réelle ~7 i/s |
| MiniCam | relais finder + mise en station | ✅ | relais testé vs M8S réel ; mise en station : table simulée → écart retrouvé à 0.00', ASTAP réel (indice → 0,75 s) ; pas encore testée sous le ciel |

Patron de branchement (Lucky/Live) : `modes/<mode>/controller.py` (live +
rejeu fichier, pause preview pendant la capture) → `api/routes_<mode>.py`
(start/stop/save/status/stack.jpg) → onglet + page dans `web/`. JSK et Galaxy
le suivent, ainsi que Collimation (sur la preview, sans RAW ni pause : overlay SVG
côté UI, verrouillage et placement manuel des cercles). Galaxy est un post-traitement :
filtre de structure sur le stack Live en cours ou sur une image de la galerie,
réglable à chaud (thread qui ne retraite qu'au changement), comparaison avant/après.

## Deux modes distants

- **Traitement sur le Pi 5** : les onglets de Rpicamera3 (Halide côté Pi, le
  navigateur ne reçoit que des résultats).
- **Traitement dans le navigateur** : les pages Multicam (Live/Lucky Stack
  WebGPU ou CPU), copiées telles quelles dans `web/multicam/`
  (`tools/sync_multicam_web.sh`), servies sous `/mc/` (bouton « Navigateur »).
  Rpicamera3 expose leurs canaux au protocole Multicam (`backend/multicam/`) :
  `/ws/raw` (crédits, présélection, ROI, 8/16 bits, zstd), `/ws/control`,
  `/system/health|time|name`. Sur Pi 5 le RAW sort déjà dépaqueté du PiSP :
  le 16 bits n'est qu'un recadrage. Mesuré en local (pose 2 ms, 1080p_bin) :
  RAW16 plein champ 25 i/s (106 Mo/s), RAW8 38 i/s, ROI 640×480 50 i/s
  (cadence capteur), présélection sans image sautée ; en HTTPS 21,5 i/s
  plein champ. Le Wi-Fi sera le vrai plafond.
- **HTTPS** (WebGPU exige une page sûre hors localhost) : `[api] https_port =
  8443` + `sudo tools/rpicamera3-tls-setup [--ca DIR]` (`--ca` = reprendre
  l'autorité de la Multicam, déjà approuvée par vos appareils) ; certificat à
  installer depuis `http://<ip>:8000/ca.crt`.
- **Comparaison des pipelines (2026-10-18, données réelles du Pi)** :
  - *Ciel profond* : sur 30 poses de M81 (IMX585, une séquence), le
    `dso_stacker.js` de Multicam est nettement meilleur que le moteur Python
    (pixels chauds et bruit de ligne corrigés sur le RAW, tri/pondération
    sur la forme des étoiles, drizzle Bayer : FWHM 7,0 contre 8,6 px, fond
    sans traînées). Il tourne tel quel sous Node sur le Pi 5 (~1,6 s/pose) :
    moteur « Multicam DSO » du Live Stack (`backend/modes/live_stack/dso_node.py`),
    même résultat que les pages Multicam du mode navigateur.
  - *Planétaire* : reprises de Multicam dans le Lucky Python — recentrage
    sur le disque avant les AP, ondelettes à trous (identiques au JS).
  - Reste : comparer Lucky navigateur vs Pi sur un même SER avec un vrai GPU.

## Infrastructure faite

- **Acquisition de base** : Photo (PNG+FITS), Vidéo (RAW12→SER avec
  justification 12-bit correcte, H.264/MJPEG), Timelapse, AllSky (auto-gain)
  — toutes faites, testées sur IMX585 réel, branchées à des routes + UI.
- **Sauvegarde des stacks** (Lucky, Live) : PNG étiré (aperçu) + FITS RGB
  float32 linéaire normalisé [0,1] (3,H,W), NSTACK/FULLSCAL en en-tête —
  retraitable dans Siril/PixInsight.
- **Étirement** (`backend/processing/stretch.py`) : gamma, asinh, GHS porté de
  Rpicamera2 (courbes identiques à 1e-7), appliqué par LUT : ~110 ms en 1080p
  contre ~1,1 s pour le GHS par pixel. Réglages propres à chaque mode.
- **SER** : lecture/écriture complète (mono/Bayer/RGB, round-trip RAW12
  vérifié) — alimente le rejeu Lucky/Live.
- **Stockage local centralisé** (`backend/storage.py`) : arborescence datée
  sur NVMe + API galerie (liste/téléchargement/disque, sécurité anti-évasion).
- **UI web** : shell responsive (tactile 1024×600 + mobile/distant), onglets,
  preview, contrôles au dixième, capture, galerie, mode nuit, MiniCam.

## Pas encore fait

- **Mise en station sous le ciel** : onglet Polar complet (poses → ASTAP → axe →
  réglage IMU en direct) mais validé seulement sur table simulée et faux MiniCam.
- **Stretch réglable dans Lucky et Galaxy** : le module `backend/processing/stretch.py`
  (gamma/asinh/GHS, LUT) est branché avec curseurs dans Live Stack seulement ;
  Lucky garde l'étirement fixe percentile+gamma, Galaxy suit celui du Live.
- **Déploiement** : overlay AP/systemd/DHCP écrit (`deploy/`) mais pas appliqué
  ni testé sur le Pi de terrain. Overlay réseau complet de Multicam (bascule
  auto AP/client, USB-gadget, relais nftables M8S) à reprendre si besoin.
- **Kiosk plein écran** : à valider sur le terrain.
- **Évaluation noyau/OS** (débit RAW12, driver IMX585, latence guidage) —
  en attente, non bloquante.

## Note données de validation

Beaucoup de modes sont validés sur données synthétiques ou de rejeu (SER
Jupiter ZWO 8-bit, RAW12 de test), faute de vraies captures IMX585 sous le
ciel. La mécanique et les performances des pipelines sont prouvées ; un
passage sur de vraies cibles (planète 12-bit, galaxie, étoile défocalisée)
reste à faire quand des captures seront disponibles.

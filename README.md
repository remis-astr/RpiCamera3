# Rpicamera3

Refonte complète de [Rpicamera2 — Halide](https://github.com/remis-astr/Rpicamera2---Halide),
qui avait accumulé 29 000 lignes dans un seul fichier Pygame après ajouts
successifs. Objectif : repartir sur un socle propre et modulaire, un mode
à la fois.

## Modes conservés

Lucky Stack, Live Stack, JSK Live, Galaxy, Collimation, MiniCam.
(Moon Mineral et Solar laissés de côté pour l'instant.)

## Décisions d'architecture

- **Backend** : FastAPI + uvicorn, un seul serveur. Modèle repris de
  [Multicam](https://github.com/remis-astr/Multicam) : un process, une API,
  servant à la fois la page HTML locale (écran tactile en navigateur
  kiosk) et l'accès distant — pas deux interfaces à maintenir. Point encore
  ouvert : vérifier en conditions réelles sur l'écran tactile du Pi 5 que
  la réactivité d'un navigateur suffit par rapport à l'actuel Pygame ; si
  ce n'est pas le cas pour certains gestes (focus manuel, déclenchement),
  on gardera un accès GPIO direct côté backend indépendant de l'UI.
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
  halide/              # pipelines Halide, un par mode, portés au fur et à mesure
web/
  index.html, static/  # une seule UI HTML, locale = distante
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

- Aucun mode métier n'est encore implémenté : le socle (serveur, capteurs,
  contrat M8S, réglages) est en place, les pipelines viennent ensuite,
  un par un, en commençant par Lucky Stack RAW.
- Pas de déploiement overlay (`etc/`, systemd, réseau AP/station) — à
  reprendre de Multicam une fois le backend applicatif stabilisé.
- Évaluation noyau/OS (débit RAW12, driver IMX585 custom, latence temps
  réel pour le guidage) — en attente, non bloquante pour le développement
  applicatif.

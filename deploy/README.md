# Déploiement Rpicamera3

Overlay à copier sur le Raspberry Pi 5.

## Topologie réseau

Rpicamera3 (RPi5, caméra principale IMX585) est le **maître** sur le
terrain : il sert un point d'accès Wi-Fi (`wlan0` en mode AP, réseau
`RPICAMERA3`, 192.168.4.1). Les autres appareils s'y connectent en client —
même principe que Multicam :

```
                    ┌─────────────────────────┐
   MiniCam ───wifi──┤  Rpicamera3 (RPi5)      │
   (guide/finder)   │  point d'accès          ├──eth0── LAN maison (dev)
   Téléphone/PC ────┤  192.168.4.1            │
   (mode distant)   └───────────┬─────────────┘
                                │ eth croisé OU USB-gadget
                            M8S (OnStepX)
```

## Bascule local ↔ distant

- **Maison (local)** : `wlan0` client du Wi-Fi de la maison, écran tactile,
  LAN. Rien de particulier.
- **Terrain (distant)** : `wlan0` en point d'accès `Rpicamera3AP`. Le DHCP
  est fourni par NetworkManager lui-même (`ipv4.method=shared`, paquet
  `dnsmasq-base` déjà installé) : pas de dnsmasq système à configurer.

Trois façons de passer de l'un à l'autre :

1. **Depuis l'UI** : bouton 📶 → « Activer le point d'accès » / « Revenir au
   Wi-Fi » (`POST /api/network/mode`). La réponse part avant la bascule ;
   un point d'accès choisi ici est « forcé » (`/run/rpicamera3/hotspot-forced`)
   et la surveillance ne le défait pas.
2. **Au démarrage, automatiquement** : le point d'accès a une priorité
   négative (-10) — il n'est qu'un repli quand aucun Wi-Fi connu n'est
   visible (sur le terrain).
3. **Surveillance** (`rpicamera3-wifi-watch.timer`, toutes les 2 min) : si
   le point d'accès est actif sans avoir été forcé, sans appareil connecté,
   et qu'un Wi-Fi connu est visible → retour en client. Corrige le cas où le
   point d'accès a gagné au démarrage avant le premier scan Wi-Fi.

`eth0` n'est jamais touché : à la maison, l'interface reste joignable par
l'Ethernet pendant et après une bascule.

Mesuré sur ce Pi (2026-10-18) : point d'accès actif en 3,8 s, retour au
Wi-Fi maison en 3 s par l'API, retour automatique par la surveillance en 10 s ;
point d'accès 5 GHz (canal 36) vérifié aussi.

### 2,4 ou 5 GHz

- **2,4 GHz (`ap_band = "bg"`, défaut)** : indispensable si un MiniCam
  (Pi Zero 2 W, 2,4 GHz seulement) doit rejoindre le point d'accès.
- **5 GHz (`ap_band = "a"`, `ap_channel = 36` à 48)** : débit bien supérieur
  pour le mode distant « navigateur » (flux RAW des pages Multicam). Pas de
  MiniCam possible sur ce réseau.

## Installation

```bash
# Service de l'API
sudo cp deploy/etc/systemd/system/rpicamera3-api.service /etc/systemd/system/

# Réseau : profil du point d'accès + surveillance
sudo cp deploy/usr/local/bin/rpicamera3-net-init deploy/usr/local/bin/rpicamera3-wifi-watch /usr/local/bin/
sudo cp deploy/etc/systemd/system/rpicamera3-net-init.service \
        deploy/etc/systemd/system/rpicamera3-wifi-watch.service \
        deploy/etc/systemd/system/rpicamera3-wifi-watch.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rpicamera3-net-init rpicamera3-wifi-watch.timer rpicamera3-api
sudo nmcli connection reload
```

Le point d'accès n'est **pas** activé par l'installation : il le sera au
prochain démarrage hors de portée d'un Wi-Fi connu, ou depuis l'UI.

## Config applicative

`/etc/rpicamera3/config.toml` (voir `backend/config.py` pour les valeurs par
défaut et toutes les clés) :

```toml
[camera]
sensor = "imx585"
raw_mode = "1080p_bin"

[api]
https_port = 8443          # HTTPS en plus (WebGPU des pages Multicam), voir tools/rpicamera3-tls-setup

[wifi]                      # lu par rpicamera3-net-init (puis redémarrer)
ap_ssid = "RPICAMERA3"
ap_psk = "changez-moi"      # 8 à 63 caractères
ap_band = "bg"              # "a" = 5 GHz
ap_channel = 0              # 0 = automatique

[minicam]
address = "192.168.4.3:8000"         # IP fixe du MiniCam sur le point d'accès
frame_path = "/preview_frame.jpg"    # ou "/guide/preview.jpg" via une M8S
ui_url = "http://192.168.4.3:8000/"
```

Le MiniCam rejoint le point d'accès avec son profil client `MinicamUplink`
(`[wifi] uplink_ssid = "RPICAMERA3"`, `uplink_ip = "192.168.4.3"` dans sa
propre config), comme il rejoint aujourd'hui le Wi-Fi `MULTICAM`.

## Non porté de Multicam

Lien USB-gadget (`minicam-net-usb`), relais nftables vers la M8S
(`m8s-forward`), DHCP USB. Ils ne servent que si la M8S ou un PC est relié
en USB au Pi 5 ; à reprendre le jour où ce montage est utilisé.

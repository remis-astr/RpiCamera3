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

- **Local (au démarrage, toujours)** : `wlan0` rejoint le Wi-Fi de la maison
  → heure par NTP ; écran tactile, LAN. Le point d'accès n'est **jamais**
  activé au démarrage (`autoconnect=false`) : un redémarrage ramène toujours
  au Wi-Fi maison.
- **Distant (à la demande)** : bouton 📶 de l'UI → choix **2,4 GHz** ou
  **5 GHz** → « Activer le point d'accès » (`POST /api/network/mode`
  `{"mode":"hotspot","band":"bg"|"a"}`). `wlan0` devient le point d'accès
  `RPICAMERA3` (192.168.4.1) ; DHCP fourni par NetworkManager lui-même
  (`ipv4.method=shared`, paquet `dnsmasq-base` déjà présent). On peut changer
  de bande sans revenir au Wi-Fi maison. « Revenir au Wi-Fi » le coupe.
- **Heure sur le terrain** : pas de NTP sans Internet ; chaque page (UI
  Rpicamera3 comme pages Multicam) envoie l'heure du navigateur à
  `/system/time`, appliquée si l'écart dépasse 5 s.

`eth0` n'est jamais touché : à la maison, l'interface reste joignable par
l'Ethernet pendant une bascule. La réponse HTTP part avant la coupure de
`wlan0`.

### 2,4 ou 5 GHz

- **2,4 GHz (canal 6)** : indispensable si un MiniCam (Pi Zero 2 W,
  2,4 GHz seulement) doit rejoindre le point d'accès.
- **5 GHz (canal 36, sans détection radar)** : débit bien supérieur pour le
  mode distant « navigateur » (flux RAW des pages Multicam). Pas de MiniCam
  possible sur ce réseau.

Mesuré sur ce Pi (2026-10-18), depuis l'API : point d'accès 5 GHz en 6 s,
passage 5 → 2,4 GHz en 5 s, retour au Wi-Fi maison en 9 s.

## Installation

```bash
# Service de l'API
sudo cp deploy/etc/systemd/system/rpicamera3-api.service /etc/systemd/system/

# Réseau : profil du point d'accès (régénéré à chaque démarrage depuis config.toml)
sudo cp deploy/usr/local/bin/rpicamera3-net-init /usr/local/bin/
sudo cp deploy/etc/systemd/system/rpicamera3-net-init.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rpicamera3-net-init rpicamera3-api
sudo nmcli connection reload
```

### MULTICAM : point d'accès pour la monture M8S (clé Wi-Fi USB)

Le M8S rejoint le Wi-Fi `MULTICAM` de la Multicam A7S (192.168.4.2 fixe). Le
Pi le sert à l'identique (hostapd, 5 GHz canal 149 80 MHz, DHCP
192.168.4.10-100, Pi en 192.168.4.1) sur une **clé Wi-Fi USB MediaTek
MT7921AU** (`wlan1`, pilote `mt7921u` du noyau) : le M8S (BCM4335, firmware
2013) refuse le point d'accès de la puce Wi-Fi du Pi (ASSOC-REJECT status 16
sur les canaux 36, 44, 149 et en 2,4 GHz, testé le 27/11/2026). `wlan0` reste
au Wi-Fi maison. Démarré à la demande depuis la vue 📶 (« Activer
MULTICAM »), jamais au démarrage.

- **Jamais en même temps que la Multicam A7S** allumée en point d'accès :
  même nom de réseau, même adresse 192.168.4.1.
- **Un seul point d'accès du Pi à la fois** : Rpicamera3AP prend aussi
  192.168.4.1 (l'API refuse l'un tant que l'autre est actif).
- Le mot de passe est celui de l'A7S, dans `/etc/rpicamera3/multicam-ap.conf`
  (root, 600), **jamais dans ce dépôt**.

```bash
sudo apt install hostapd && sudo systemctl mask hostapd   # service Debian inutilisé
sudo install -d /etc/rpicamera3
sudo install -m 600 deploy/etc/rpicamera3/multicam-ap.conf.example /etc/rpicamera3/multicam-ap.conf
sudo nano /etc/rpicamera3/multicam-ap.conf     # wpa_passphrase = clé de l'A7S
sudo cp deploy/etc/NetworkManager/conf.d/90-rpicamera3-multicam.conf /etc/NetworkManager/conf.d/
sudo cp deploy/etc/systemd/system/rpicamera3-multicam-{ap,dhcp}.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo nmcli general reload conf
```

Mesuré (27/11/2026, M8S à 3 m) : M8S associé en 5 s, 80 MHz VHT-MCS 9
(390 Mbit/s), signal −38 dBm.

### Démarrage auto sur l'écran local (backend + UI kiosk)

Service utilisateur (session graphique), à la place de `rpicamera3-api` :
il lance `start_rpicamera3.sh`, qui ferme le splash SINOK
(`~/.config/systemd/user/sinok-splash.service`, hors dépôt) une fois le
kiosk affiché.

```bash
cp deploy/home/admin/.config/systemd/user/rpicamera3.service ~/.config/systemd/user/
systemctl --user disable rpicamera2.service    # ancien lanceur (+ ~/.config/autostart/rpicamera2.desktop)
systemctl --user daemon-reload
systemctl --user enable rpicamera3.service
```

Splash : `tools/splash/rpicamera3_splash.py`, lancé par
`deploy/home/admin/.config/systemd/user/sinok-splash.service` (nom historique).
Règles labwc à ajouter dans `~/.config/labwc/rc.xml`, juste avant
`</openbox_config>` (puis `kill -HUP $(pgrep -x labwc)`) :

- le splash toujours au premier plan, pour qu'une invite du trousseau GNOME
  ouverte au démarrage passe derrière lui ;
- l'interface (Chromium `--kiosk`, identifiant `chrome-127.0.0.1…`) sans
  bordure. Kiosk se met lui-même en plein écran, sans les messages de
  Chromium : **pas de `ToggleFullscreen`** ici, il l'en ferait ressortir.
  Avec deux écrans, labwc peut ouvrir la fenêtre sur celui où est la souris.

```xml
<windowRules>
  <windowRule identifier="rpicamera3-splash"><action name="ToggleAlwaysOnTop"/></windowRule>
  <windowRule identifier="chrome-127.0.0.1*" serverDecoration="no">
    <action name="MoveToOutput" output="HDMI-A-1"/>
  </windowRule>
</windowRules>
```

Quitter : bouton de l'en-tête (écran du Pi seulement). Pour relancer, l'icône :

```bash
cp deploy/home/admin/.local/share/applications/rpicamera3.desktop ~/.local/share/applications/
cp deploy/home/admin/.local/share/applications/rpicamera3.desktop ~/Desktop/
```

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
ap_band = "bg"              # bande par défaut ("a" = 5 GHz), changeable depuis l'UI
ap_channel = 0              # 0 = 6 en 2,4 GHz, 36 en 5 GHz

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

## Plate solving (Skyshot)

Service Rust repris de Multicam-A7S (`native/platesolve`, Skyshot Solver
Apache-2.0), démarré à la demande par son socket utilisateur, arrêté après
5 min sans requête. Sert à Capture (✦ Résoudre, ciel sur l'aperçu), JSK
(résolution, ciel sur l'image et dans le MP4), AllSky (étalonnage de séance,
constellations sur la vidéo) et au WCS des FITS Live/Galaxy/JSK.

```sh
# Rust (une fois, sans root)
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --no-modify-path
# Construction (~5 min sur Pi 5 ; plafonnée en mémoire, priorité basse)
cd ~/RpiCamera3/native/platesolve
systemd-run --user --wait --collect -p MemoryMax=1600M -p Nice=10 -p WorkingDirectory=$PWD \
    /bin/sh -c 'PATH=$HOME/.cargo/bin:$PATH cargo build --release --locked -j3'
cp target/release/minicam-platesolve .
# Index « Full learned » (843 Mo, usage NON COMMERCIAL) → ~/.local/share/rpicamera3/skyshot
sh install_index.sh
# Unités utilisateur
cp ~/RpiCamera3/deploy/home/admin/.config/systemd/user/rpicamera3-platesolve.* ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now rpicamera3-platesolve.socket
# Test : .venv/bin/python -m tools.platesolve_test images*.fits
```

Mesures (2,8 mm, IMX585) : 2-3 s par résolution, 11 s la première après un
démarrage (index lu sur le SSD). `deploy/etc/systemd/system/user@.service.d/`
délègue le contrôleur mémoire, mais le plafond de 500 Mo n'est pas appliqué
tant que `cgroup_enable=memory` manque à `cmdline.txt` (voir le fichier).

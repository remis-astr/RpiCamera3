# Déploiement Rpicamera3

Overlay à copier sur le Raspberry Pi 5. **Ne jamais appliquer ces fichiers
sur la machine de dev à distance sans précaution** : activer le mode point
d'accès bascule `wlan0` en AP et coupe le WiFi client (seul `eth0` reste).

## Topologie réseau

Rpicamera3 (RPi5, caméra principale IMX585) est le **maître** : il sert un
hotspot WiFi (`wlan0` en mode AP, SSID `Rpicamera3`, 192.168.4.1). Les
autres appareils s'y connectent en **client** — même principe que Multicam :

```
                    ┌─────────────────────────┐
   Minicam ───wifi──┤  Rpicamera3 (RPi5)      │
   (guide/finder)   │  hotspot 192.168.4.1    ├──eth0── LAN maison (dev)
   Téléphone/PC ────┤  (mode distant)         │
   (mode distant)   └───────────┬─────────────┘
                                │ eth croisé OU USB-gadget
                            M8S (OnStepX)
```

- **Minicam** : rejoint le hotspot, reçoit une IP DHCP (idéalement fixée par
  MAC, voir `dnsmasq.d/rpicamera3-ap.conf`). Le relais finder de Rpicamera3
  (`[minicam] address`) pointe sur cette IP, chemin `/preview_frame.jpg`.
- **M8S** : lien ethernet croisé direct RPi5 ↔ M8S, ou USB-gadget. Rpicamera3
  expose déjà `/guide/frame` + `/ws/control` (contrat Multicam) pour servir
  de caméra de guidage à m8s-ctrl à la place de Multicam.
- **Mode distant** : un téléphone/PC sur le hotspot ouvre la même page web
  que l'écran tactile local — une seule UI (voir architecture générale).

## Installation

```bash
sudo cp deploy/etc/systemd/system/rpicamera3-api.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rpicamera3-api

# Point d'accès WiFi (adapter le psk d'abord !)
sudo cp deploy/etc/NetworkManager/system-connections/Rpicamera3AP.nmconnection.example \
        /etc/NetworkManager/system-connections/Rpicamera3AP.nmconnection
sudo nano /etc/NetworkManager/system-connections/Rpicamera3AP.nmconnection   # psk=...
sudo chmod 600 /etc/NetworkManager/system-connections/Rpicamera3AP.nmconnection
sudo nmcli connection reload

# DHCP du hotspot
sudo apt install -y dnsmasq
sudo cp deploy/etc/dnsmasq.d/rpicamera3-ap.conf /etc/dnsmasq.d/
sudo systemctl restart dnsmasq

# Activer l'AP (coupe le WiFi client !) :
sudo nmcli connection up Rpicamera3AP
```

## Config applicative

`/etc/rpicamera3/config.toml` (voir `backend/config.py` pour les valeurs par
défaut et toutes les clés) :

```toml
[camera]
sensor = "imx585"
raw_mode = "1080p_bin"

[role]
mode = "standalone"      # ou "m8s-guide"

[minicam]
address = "192.168.4.20"             # IP de la Minicam sur le hotspot
frame_path = "/preview_frame.jpg"    # ou "/guide/preview.jpg" via une M8S
ui_url = "http://192.168.4.20/"      # UI complète de la Minicam
```

## Non encore porté (overlay Multicam plus complet)

Multicam a en plus : bascule auto AP/client (`net-init` génère les profils
depuis la config), lien USB-gadget (`minicam-net-usb`), surveillance d'uplink
WiFi, relais nftables M8S, TLS. À reprendre si besoin — ici on fournit le
socle AP + service + DHCP, suffisant pour la topologie maître/client de base.

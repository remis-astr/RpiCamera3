#!/bin/bash
# Lancement local de Rpicamera3 : backend FastAPI + UI en plein écran.
# Mode distant : rien à faire ici, le même serveur est déjà joignable sur le
# réseau (host 0.0.0.0) — un navigateur distant ouvre la même page.
set -e

cd "$(dirname "$0")"

# L'UI s'ouvre en Wayland natif : attendre le socket du compositeur (au boot
# le service démarre avant que la session ait exporté WAYLAND_DISPLAY).
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
echo "[Rpicamera3] Attente du système graphique..."
for i in $(seq 1 60); do
    if [ -S "$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY" ]; then
        break
    fi
    sleep 1
done

echo "[Rpicamera3] Démarrage du backend..."
.venv/bin/python -m backend >> /home/admin/rpicamera3.log 2>&1 &
BACKEND_PID=$!

# Attendre que /api/health réponde avant d'ouvrir le navigateur, plutôt
# qu'un sleep fixe qui serait soit trop court (page blanche) soit trop
# long (démarrage perçu comme lent) selon la charge du Pi au boot.
for i in $(seq 1 60); do
    if curl -s -o /dev/null http://127.0.0.1:8000/api/health; then
        break
    fi
    sleep 1
done

# Fenêtre d'application Wayland, pas --kiosk : en kiosk, Chromium est en
# plein écran dès l'ouverture et labwc le laisse sur l'écran où est la
# souris (l'écran HDMI 2 quand il est branché). La règle labwc sur son
# identifiant (chrome-127.0.0.1*, voir deploy/README.md) l'envoie sur
# l'écran 7" (HDMI-A-1), sans bordure, puis le passe en plein écran.
# Profil Chromium à part : l'UI n'hérite pas des réglages expérimentaux
# (chrome://flags) du navigateur de l'utilisateur, qui faisaient afficher
# une barre d'avertissement en haut de l'écran.
echo "[Rpicamera3] Ouverture de l'UI en plein écran..."
chromium \
    --app=http://127.0.0.1:8000/ \
    --user-data-dir="$HOME/.config/rpicamera3-kiosk" \
    --ozone-platform=wayland \
    --disable-session-crashed-bubble \
    --disable-infobars \
    --noerrdialogs \
    --password-store=basic \
    --check-for-update-interval=31536000 \
    >> /home/admin/rpicamera3.log 2>&1 &
CHROMIUM_PID=$!

# Fermer le splash (sinok-splash.service) une fois la fenêtre kiosk affichée
# par-dessus, pour ne pas laisser voir le bureau entre les deux, et pas avant
# la fin de son animation (8 s depuis son lancement, cf. son fichier PID).
sleep 3
SPLASH_PID_FILE=/tmp/sinok_splash.pid
for i in $(seq 1 20); do
    [ -f "$SPLASH_PID_FILE" ] || break
    [ $(( $(date +%s) - $(stat -c %Y "$SPLASH_PID_FILE") )) -ge 9 ] && break
    sleep 0.5
done
pkill -f 'sinok_splash.py|rpicamera3_splash.py' 2>/dev/null || true

wait "$BACKEND_PID" "$CHROMIUM_PID"

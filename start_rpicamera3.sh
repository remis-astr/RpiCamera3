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

# Splash : l'âge de son fichier PID est le temps écoulé depuis le début de la
# vidéo (9 s). La fenêtre kiosk s'affiche PAR-DESSUS le splash environ 1,5 s
# après son lancement : l'ouvrir plus tôt cacherait la fin de l'animation.
SPLASH_PID_FILE=/tmp/sinok_splash.pid
splash_wait() {
    for i in $(seq 1 60); do
        [ -f "$SPLASH_PID_FILE" ] || return 0
        started=$(stat -c %Y "$SPLASH_PID_FILE" 2>/dev/null) || return 0
        [ $(( $(date +%s) - started )) -ge "$1" ] && return 0
        sleep 0.25
    done
}
splash_wait 9

# Fenêtre Chromium (options et raisons : open_ui.sh)
echo "[Rpicamera3] Ouverture de l'UI en plein écran..."
./open_ui.sh >> /home/admin/rpicamera3.log 2>&1 &
CHROMIUM_PID=$!

# Fermer le splash une fois la fenêtre affichée par-dessus, pour ne pas laisser
# voir le bureau entre les deux.
sleep 3
pkill -f 'sinok_splash.py|rpicamera3_splash.py' 2>/dev/null || true

wait "$BACKEND_PID" "$CHROMIUM_PID"

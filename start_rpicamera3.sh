#!/bin/bash
# Lancement local de Rpicamera3 : backend FastAPI + UI en plein écran kiosk.
# Mode distant : rien à faire ici, le même serveur est déjà joignable sur le
# réseau (host 0.0.0.0) — un navigateur distant ouvre la même page.
set -e

cd "$(dirname "$0")"

echo "[Rpicamera3] Attente du système graphique..."
for i in $(seq 1 60); do
    if [ -n "$DISPLAY" ] || [ -S /tmp/.X11-unix/X0 ]; then
        break
    fi
    sleep 1
done
export DISPLAY="${DISPLAY:-:0}"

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

echo "[Rpicamera3] Ouverture de l'UI en kiosk..."
chromium \
    --kiosk \
    --window-size=1024,600 \
    --window-position=0,0 \
    --disable-session-crashed-bubble \
    --disable-infobars \
    --noerrdialogs \
    --password-store=basic \
    --check-for-update-interval=31536000 \
    http://127.0.0.1:8000/ \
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

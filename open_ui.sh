#!/bin/bash
# Fenêtre locale de Rpicamera3 (Chromium en kiosk). Remplace le shell : le
# PID reste celui de Chromium.
# --kiosk : ni bulle « quitter le plein écran » au survol du haut, ni message
# à l'entrée en plein écran. Les boîtes de confirmation de l'application
# restent affichées. On quitte par le bouton Quitter de l'interface.
# Profil Chromium à part : l'UI n'hérite pas des réglages expérimentaux
# (chrome://flags) du navigateur de l'utilisateur, qui faisaient afficher
# une barre d'avertissement en haut de l'écran.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
exec chromium \
    --kiosk \
    --app=http://127.0.0.1:8000/ \
    --user-data-dir="$HOME/.config/rpicamera3-kiosk" \
    --ozone-platform=wayland \
    --disable-session-crashed-bubble \
    --disable-infobars \
    --noerrdialogs \
    --password-store=basic \
    --check-for-update-interval=31536000

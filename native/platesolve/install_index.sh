#!/bin/sh
# Installe l'index Skyshot « Full learned » (≈ 843 Mo, données à usage NON
# COMMERCIAL, voir son LICENSE-DATA.txt) dans ~/.local/share/rpicamera3/skyshot,
# avec le téléchargeur vérifié du dépôt Skyshot (copie récupérée par cargo à la
# construction du service). À lancer une fois, en utilisateur ; jamais dans le dépôt.
# Repris de Multicam-A7S (system/minicam-platesolve-index).
set -e
dest="$HOME/.local/share/rpicamera3/skyshot"
[ -d "$dest/index" ] && { echo "index déjà installé : $dest/index"; exit 0; }
src=$(find "$HOME/.cargo/git/checkouts" -maxdepth 2 -type d -path '*skyshot-solver*' | sort | tail -1)
[ -f "$src/tools/fetch_data.py" ] || { echo "dépôt Skyshot introuvable : construire d'abord le service (build.sh)"; exit 1; }
mkdir -p "$(dirname "$dest")"
tmp=$(mktemp -d "$(dirname "$dest")/skyshot-dl.XXXXXX")
python3 "$src/tools/fetch_data.py" --preset full --cache "$tmp/cache" --dest "$tmp/full"
mv "$tmp/full" "$dest"
rm -r "${tmp:?}"
echo "index installé : $dest/index"

#!/usr/bin/env bash
# Recopie les pages web de Multicam (traitement navigateur, WebGPU) dans
# web/multicam/, SANS les modifier : Rpicamera3 les sert sous /mc/ et
# réécrit seulement les chemins /static/ → /mc/ à la volée
# (backend/multicam/pages.py). Usage : tools/sync_multicam_web.sh [réf git]
set -euo pipefail
ref="${1:-HEAD}"
root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
gh repo clone remis-astr/Multicam "$tmp/mc" -- -q
git -C "$tmp/mc" checkout -q "$ref"
rsync -a --delete "$tmp/mc/opt/minicam/web/" "$root/web/multicam/"
commit="$(git -C "$tmp/mc" log -1 --format='%h %cs %s')"
echo "remis-astr/Multicam opt/minicam/web @ $commit" > "$root/web/multicam/SOURCE"
echo "web/multicam ← Multicam $commit"

"""Timelapse — acquisition séquentielle sur intervalle, sessions nommées.

Pattern repris de Multicam (routes_timelapse.py côté Multicam) : une
session = un dossier horodaté, une tâche de fond qui capture sur intervalle
jusqu'à une fin (durée ou nombre de frames), événements de progression
diffusés aux clients connectés, liste/preview/suppression de sessions.

Rpicamera2 ajoutait en plus un stacking timelapse (empilement des frames de
la session) — à réévaluer une fois la session de base posée : est-ce que ça
reste un besoin réel, ou est-ce que Live Stack couvre déjà ce cas d'usage ?

Rien d'implémenté encore.
"""

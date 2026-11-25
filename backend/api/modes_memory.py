"""Un seul mode de traitement « chargé » à la fois.

Le Pi 5 n'a que 4 Go : chaque contrôleur de mode, créé à la première visite
de son onglet, gardait ses tampons de travail indéfiniment (pool Lucky de
centaines de Mo, accumulateurs Live, processus Node du moteur Multicam,
tampons JSK). Au démarrage d'un mode, les autres libèrent leurs tampons ;
leur dernier résultat (image affichée, sauvegarde) reste disponible.
"""
from __future__ import annotations

import gc
import logging

log = logging.getLogger(__name__)

_MODES = {"lucky": "lucky", "live": "livestack", "jsk": "jsk", "galaxy": "galaxy"}


def release_others(app, keep: str) -> None:
    for name, attr in _MODES.items():
        if name == keep:
            continue
        ctrl = getattr(app.state, attr, None)
        if ctrl is not None and hasattr(ctrl, "release"):
            try:
                ctrl.release()
            except Exception:
                log.exception("Libération du mode %s impossible", name)
    gc.collect()

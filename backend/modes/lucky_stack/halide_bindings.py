"""Ré-export de la couche Halide partagée (voir backend/halide/bindings.py).

Historiquement les bindings vivaient ici ; ils ont été promus en couche
partagée quand Live Stack a eu besoin du même debayer/stacking. Ce module
reste pour ne pas casser les imports existants du mode Lucky Stack.
"""
from backend.halide.bindings import (  # noqa: F401
    debayer_f32,
    ncc_align,
    raw_preprocess,
    sharpness_mc,
)

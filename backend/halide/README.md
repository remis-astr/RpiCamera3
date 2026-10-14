# Pipelines Halide

Rpicamera2 a déjà des pipelines Halide AOT fonctionnels (`libastrostack/halide/`
dans l'ancien projet) : JSK, lucky_raw, lucky_stack, lucky_score, denoise,
guided_filter. Objectif pour Rpicamera3 :

1. **Porter** ceux qui tiennent déjà la route (JSK HDR+débruitage, GHS
   stretch) sans réécriture — juste rebuild AOT contre la nouvelle structure
   de projet.
2. **Refondre l'alignement du Lucky Stack RAW.** L'enquête sur Multicam a
   montré que sa supériorité perçue ne vient pas de Halide (Multicam n'en a
   pas — il délègue l'empilement à WebGPU côté navigateur) mais de son
   algorithme d'alignement : une grille de points (façon AutoStakkert!3 /
   WinJUPOS, appariement d'étoiles par invariants de triangles + transformée
   locale par patch) au lieu d'un décalage global unique (corrélation de
   phase FFT) comme l'actuel `lucky_raw_pipeline.cpp`. Un décalage global ne
   corrige qu'une translation rigide ; une grille de points corrige la
   distorsion de seeing non uniforme à travers le champ.
   → Décision prise pour Rpicamera3 : on garde le calcul **côté Pi en
   Halide** (pas de dépendance à un navigateur compatible WebGPU, cohérent
   avec la philosophie "pipeline Halide dès que ça apporte un gain"), mais
   on réimplémente l'algorithme à grille de points de Multicam par-dessus,
   plutôt que le simple décalage global actuel.
3. Chaque mode (`backend/modes/*`) n'embarque que ses propres pipelines —
   pas de monolithe partagé comme l'ancien `libastrostack/halide/`.

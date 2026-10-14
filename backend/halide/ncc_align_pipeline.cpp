/**
 * Halide AOT Generator — Alignement multi-points par corrélation croisée
 * normalisée (NCC), portage de l'algorithme Lucky Stack de Multicam
 * (webgpu_template_match.js, variante "single-phase" + raffinement
 * parabolique — voir justification du choix ci-dessous).
 *
 * Par AP (point d'alignement) et par frame :
 *   1. Extraction du patch de référence (patch_size × patch_size, centré sur
 *      l'AP) dans `ref`.
 *   2. Recherche exhaustive de corrélation croisée normalisée sur tous les
 *      décalages entiers dans [-search_radius, +search_radius]² par rapport
 *      à `frame`.
 *   3. Raffinement sub-pixel par ajustement parabolique du score NCC autour
 *      du pic entier (indépendamment en x et y).
 *   4. Qualité mise à 0 si le patch apparié déborde du cadre de l'image.
 *
 * Écart volontaire par rapport à Multicam : pas de pré-flou gaussien ni de
 * recherche "deux phases". Chez Multicam, le flou sert à éviter que le NCC
 * n'accroche le motif de démosaïçage de l'image RGBA déjà débayérisée sur
 * laquelle il travaille (voir commentaire "prevents demosaic pattern
 * snapping" dans webgpu_template_match.js). Notre pipeline RAW aligne sur
 * G1 — un seul canal Bayer extrait, jamais interpolé — ce motif de
 * démosaïçage n'existe donc pas dans ce domaine : le flou anti-crantage
 * n'a pas de raison d'être ici. La variante "deux phases" de Multicam est
 * par ailleurs structurellement redondante avec la simple (même donnée
 * floutée recherchée deux fois, juste sur une fenêtre plus étroite en phase
 * 2) et n'apporte pas de raffinement sub-pixel contrairement à la variante
 * simple — on porte donc la variante simple (NCC directe + parabolique),
 * qui est à la fois plus simple et complète.
 *
 * NCC calculée par la formule algébrique à une passe (Σts - n·mT·mS) /
 * √((ΣT²-n·mT²)(ΣS²-n·mS²)) plutôt que les deux passes (moyenne puis
 * variance) du shader WGSL d'origine — même résultat, les statistiques du
 * template (ΣT, ΣT²) ne dépendent pas du décalage testé et ne sont
 * calculées qu'une fois par AP, pas une fois par candidat comme chez
 * Multicam.
 *
 * Entrées  : ref, frame (float32, G1 half-res ou pleine résolution selon
 *            l'appelant), ap_x/ap_y (positions des APs, int32),
 *            patch_size, search_radius (runtime), frame_w/frame_h (pour le
 *            rejet de qualité en bord de cadre).
 * Sorties  : out_dx, out_dy (float32, décalage frame→ref sub-pixel),
 *            out_quality (float32, score NCC ∈ [-1,1], 0 si rejeté).
 */

#include "Halide.h"
using namespace Halide;

class NccAlign : public Generator<NccAlign> {
public:
    Input<Buffer<float, 2>> ref{"ref"};
    Input<Buffer<float, 2>> frame{"frame"};
    Input<Buffer<int32_t, 1>> ap_x{"ap_x"};
    Input<Buffer<int32_t, 1>> ap_y{"ap_y"};

    Input<int32_t> patch_size{"patch_size", 20};
    Input<int32_t> search_radius{"search_radius", 16};
    Input<int32_t> frame_w{"frame_w"};
    Input<int32_t> frame_h{"frame_h"};

    Output<Buffer<float, 1>> out_dx{"out_dx"};
    Output<Buffer<float, 1>> out_dy{"out_dy"};
    Output<Buffer<float, 1>> out_quality{"out_quality"};

    // ── Membres accessibles depuis schedule() ────────────────────────────────
    Func refc, framec, tmpl, tstats, sstats, ncc, nccb, best;
    RDom rp, rs;
    Var i{"i"}, tx{"tx"}, ty{"ty"}, ox{"ox"}, oy{"oy"};

    void generate() {
        refc   = BoundaryConditions::repeat_edge(ref);
        framec = BoundaryConditions::repeat_edge(frame);

        Expr half = patch_size / 2;

        // 1. Patch de référence par AP (simple gather, pas de réduction)
        tmpl = Func("tmpl");
        tmpl(i, tx, ty) = refc(ap_x(i) - half + tx, ap_y(i) - half + ty);

        // 2. Statistiques du template — une fois par AP, indépendant du décalage
        rp = RDom(0, patch_size, 0, patch_size, "rp");
        tstats = Func("tstats");
        tstats(i) = Tuple(0.0f, 0.0f);
        Expr tv = tmpl(i, rp.x, rp.y);
        tstats(i) = Tuple(tstats(i)[0] + tv, tstats(i)[1] + tv * tv);

        // 3. Statistiques de recherche par (AP, décalage candidat)
        sstats = Func("sstats");
        sstats(i, ox, oy) = Tuple(0.0f, 0.0f, 0.0f);
        Expr sv  = framec(ap_x(i) - half + rp.x + ox, ap_y(i) - half + rp.y + oy);
        Expr tv2 = tmpl(i, rp.x, rp.y);
        sstats(i, ox, oy) = Tuple(sstats(i, ox, oy)[0] + sv,
                                   sstats(i, ox, oy)[1] + sv * sv,
                                   sstats(i, ox, oy)[2] + sv * tv2);

        // 4. NCC algébrique à une passe
        ncc = Func("ncc");
        Expr n      = cast<float>(patch_size) * cast<float>(patch_size);
        Expr mean_t = tstats(i)[0] / n;
        Expr mean_s = sstats(i, ox, oy)[0] / n;
        Expr var_t  = tstats(i)[1] - n * mean_t * mean_t;
        Expr var_s  = sstats(i, ox, oy)[1] - n * mean_s * mean_s;
        Expr cov_ts = sstats(i, ox, oy)[2] - n * mean_t * mean_s;
        Expr denom  = sqrt(max(var_t * var_s, 0.0f));
        ncc(i, ox, oy) = select(denom < 0.0001f, 0.0f, cov_ts / denom);

        // Version bornée (clamp) de ncc pour le raffinement sub-pixel : les
        // accès bx±1/by±1 peuvent sortir de [-search_radius, search_radius]
        // quand le pic est en bord de fenêtre — le résultat est alors ignoré
        // par le select() du raffinement, mais Halide évalue les deux
        // branches d'un select (pas de court-circuit), donc l'accès doit
        // rester valide même quand sa valeur ne sera pas utilisée.
        nccb = BoundaryConditions::repeat_edge(
            ncc, {{Expr(), Expr()},
                  {-search_radius, 2 * search_radius + 1},
                  {-search_radius, 2 * search_radius + 1}});

        // 5. Meilleur candidat entier par AP (max NCC) — argmax via Tuple
        rs = RDom(-search_radius, 2 * search_radius + 1,
                  -search_radius, 2 * search_radius + 1, "rs");
        best = Func("best");
        best(i) = Tuple(-2.0f, 0, 0);  // score, ox, oy — -2 < tout NCC valide [-1,1]
        Expr cur      = ncc(i, rs.x, rs.y);
        Expr improve  = cur > best(i)[0];
        best(i) = Tuple(select(improve, cur, best(i)[0]),
                         select(improve, rs.x, best(i)[1]),
                         select(improve, rs.y, best(i)[2]));

        Expr bscore = best(i)[0];
        Expr bx     = best(i)[1];
        Expr by     = best(i)[2];

        // 6. Raffinement sub-pixel parabolique (indépendant x/y)
        Expr can_x  = bx > -search_radius && bx < search_radius;
        Expr sL     = nccb(i, bx - 1, by);
        Expr sR     = nccb(i, bx + 1, by);
        Expr denomX = sL - 2.0f * bscore + sR;
        Expr subDx  = select(can_x && abs(denomX) > 0.0001f,
                              clamp(0.5f * (sL - sR) / denomX, -0.5f, 0.5f),
                              0.0f);

        Expr can_y  = by > -search_radius && by < search_radius;
        Expr sU     = nccb(i, bx, by - 1);
        Expr sD     = nccb(i, bx, by + 1);
        Expr denomY = sU - 2.0f * bscore + sD;
        Expr subDy  = select(can_y && abs(denomY) > 0.0001f,
                              clamp(0.5f * (sU - sD) / denomY, -0.5f, 0.5f),
                              0.0f);

        Expr final_dx = cast<float>(bx) + subDx;
        Expr final_dy = cast<float>(by) + subDy;

        // 7. Rejet de qualité si le patch apparié déborde du cadre
        Expr mx  = cast<float>(ap_x(i)) + final_dx;
        Expr my  = cast<float>(ap_y(i)) + final_dy;
        Expr hf  = cast<float>(half);
        Expr oob = (mx - hf < 0.0f) || (my - hf < 0.0f) ||
                   (mx + hf >= cast<float>(frame_w)) || (my + hf >= cast<float>(frame_h));

        out_dx(i)      = final_dx;
        out_dy(i)      = final_dy;
        out_quality(i) = select(oob, 0.0f, bscore);
    }

    void schedule() {
        // Les APs (dimension i) sont totalement indépendants → parallélisme
        // trivial sur les 4 cœurs du Pi 5. Le coût dominant est sstats :
        // n_aps × (2·sr+1)² candidats × patch² MAC (profilé à ~42 ms/frame
        // en compute_root pur sur 82 APs). On parallélise sur i et on
        // vectorise sur ox (colonne de la fenêtre de recherche, contiguë) —
        // 8 décalages candidats calculés par registre NEON.
        tmpl.compute_root()
            .parallel(i);
        tstats.compute_root()
              .parallel(i);
        tstats.update(0)
              .parallel(i);

        // sstats : parallèle sur i (APs indépendants), vectorisé sur ox.
        // rp reste innermost — tester ox innermost (rp dehors) s'est révélé
        // plus lent : les 3 buffers du Tuple sstats sont thrashés en
        // load-modify-store à chaque pas de rp (mesuré 56 vs 37 ms).
        sstats.compute_root()
              .parallel(i)
              .vectorize(ox, 8);
        sstats.update(0)
              .reorder(rp.x, rp.y, ox, oy, i)
              .parallel(i)
              .vectorize(ox, 8);

        ncc.compute_root()
           .parallel(i)
           .vectorize(ox, 8);

        best.compute_root()
            .parallel(i);
        best.update(0)
            .parallel(i);
    }
};

HALIDE_REGISTER_GENERATOR(NccAlign, ncc_align)

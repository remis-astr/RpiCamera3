/**
 * Halide AOT Generator — Scoring de netteté per-frame (Lucky Stack RAW)
 *
 * 5 variantes compilées séparément (GeneratorParam<int> method) :
 *   0 = local_variance  : Var(ROI)            — 1 passe, Tuple 2 accumulateurs
 *   1 = laplacian       : Var(Lap(ROI))       — 1 passe, stencil 5 pts inline
 *   2 = tenengrad       : E[Gx²+Gy²]          — 1 passe, stencil Sobel inline
 *   3 = gradient        : E[√(Gx²+Gy²)]       — 1 passe, stencil Sobel + sqrt
 *   4 = sharpness_mc    : std(Lap(pyrDown(ROI))) / mean(pyrDown(ROI)), masqué
 *                         sur les pixels > 30% du pic — portage de
 *                         Preselector._sharpness() de Multicam (routes_raw_
 *                         stream.py). Validé empiriquement sur de vraies
 *                         frames Jupiter (ZWO ASI224MC, 2026-10-14) : un
 *                         Laplacien direct sur G1 brut (méthode 1) mesure
 *                         surtout le bruit — corrélation ~0,10 avec cette
 *                         méthode sur les scores, stack top-20 visiblement
 *                         moins net. Le flou pyrDown avant Laplacien est ce
 *                         qui change tout : il supprime le bruit pixel à
 *                         pixel pour ne garder que la structure réelle.
 *
 * Avantage vs OpenCV/NumPy :
 *   Fusion complète : Gx, Gy calculés dans les registres NEON, pas de buffers
 *   intermédiaires. Trafic mémoire réduit de 4× pour tenengrad/gradient.
 *
 *   Vectorisation NEON de la boucle de réduction (4 float32/cycle via arm_dot_prod).
 *
 * Entrée  : float32 G1 half-res (extrait par LuckyPreprocess)
 * Params  : roi_x0, roi_y0, roi_w, roi_h (en coordonnées G1 half-res)
 * Sortie  : Buffer<float,1> de 1 élément = le score
 *
 * Noms générés dans le Makefile :
 *   lucky_score_var_hal, lucky_score_lap_hal,
 *   lucky_score_ten_hal, lucky_score_grad_hal
 */

#include "Halide.h"
using namespace Halide;

class LuckyScore : public Generator<LuckyScore> {
public:
    // ── Paramètre compile-time ────────────────────────────────────────────────
    GeneratorParam<int> method{"method", 1};  // 0=var 1=lap 2=tenengrad 3=gradient

    // ── Entrée ────────────────────────────────────────────────────────────────
    Input<Buffer<float, 2>> g1{"g1"};

    // ── ROI runtime (coordonnées dans G1 half-res) ────────────────────────────
    Input<int32_t> roi_x0{"roi_x0", 0};
    Input<int32_t> roi_y0{"roi_y0", 0};
    Input<int32_t> roi_w {"roi_w",  256};
    Input<int32_t> roi_h {"roi_h",  256};

    // ── Sortie : 1 élément = score ────────────────────────────────────────────
    Output<Buffer<float, 1>> score{"score"};

    // ── Membres accessibles depuis schedule() ────────────────────────────────
    Func g1c, acc;
    RDom r;
    Var  c0{"c0"};  // dimension de la sortie scalaire (taille = 1)

    // ── Membres spécifiques à method==4 (sharpness_mc) ───────────────────────
    Func down, peak_acc, acc2;

    void generate() {
        g1c = BoundaryConditions::repeat_edge(g1);
        r   = RDom(roi_x0, roi_w, roi_y0, roi_h, "r");

        if (method == 0) {
            // ── local_variance : Var(X) = E[X²] - E[X]² ─────────────────────
            // Tuple 2 accumulateurs : (ΣX, ΣX²) en une seule passe
            acc = Func("acc");
            acc() = Tuple(0.0f, 0.0f);
            Expr val = g1c(r.x, r.y);
            acc() = Tuple(acc()[0] + val,
                          acc()[1] + val * val);

            Expr n  = cast<float>(roi_w) * cast<float>(roi_h);
            Expr mn = acc()[0] / n;
            score(c0) = acc()[1] / n - mn * mn;

        } else if (method == 1) {
            // ── laplacian : Var(Lap(X)) ───────────────────────────────────────
            // Kernel OpenCV Laplacian ksize=3 : séparable [1,-2,1]⊗[1,2,1]
            // → noyau 2D = [2,0,2 ; 0,-8,0 ; 2,0,2]
            // (différent du Laplacien 5-pts mathématique [0,1,0;1,-4,1;0,1,0])
            // Centre : -8, diagonales : +2, croix : 0
            acc = Func("acc");
            acc() = Tuple(0.0f, 0.0f);
            Expr lap = -8.0f * g1c(r.x,   r.y  )
                       + 2.0f * g1c(r.x-1, r.y-1)
                       + 2.0f * g1c(r.x+1, r.y-1)
                       + 2.0f * g1c(r.x-1, r.y+1)
                       + 2.0f * g1c(r.x+1, r.y+1);
            acc() = Tuple(acc()[0] + lap,
                          acc()[1] + lap * lap);

            Expr n  = cast<float>(roi_w) * cast<float>(roi_h);
            Expr mn = acc()[0] / n;
            score(c0) = acc()[1] / n - mn * mn;

        } else if (method == 2) {
            // ── tenengrad : E[Gx²+Gy²] ───────────────────────────────────────
            // Sobel x :  [-1,0,+1 / -2,0,+2 / -1,0,+1]
            // Sobel y :  [-1,-2,-1 / 0,0,0 / +1,+2,+1]
            // Gx et Gy restent dans les registres — 0 buffer intermédiaire
            acc = Func("acc");
            acc() = 0.0f;
            Expr gx = - g1c(r.x-1, r.y-1) + g1c(r.x+1, r.y-1)
                      - 2.0f*g1c(r.x-1, r.y  ) + 2.0f*g1c(r.x+1, r.y  )
                      - g1c(r.x-1, r.y+1) + g1c(r.x+1, r.y+1);
            Expr gy = - g1c(r.x-1, r.y-1) - 2.0f*g1c(r.x, r.y-1) - g1c(r.x+1, r.y-1)
                      + g1c(r.x-1, r.y+1) + 2.0f*g1c(r.x, r.y+1) + g1c(r.x+1, r.y+1);
            acc() += gx*gx + gy*gy;

            Expr n = cast<float>(roi_w) * cast<float>(roi_h);
            score(c0) = acc() / n;

        } else if (method == 3) {
            // ── gradient : E[√(Gx²+Gy²)] ─────────────────────────────────────
            acc = Func("acc");
            acc() = 0.0f;
            Expr gx = - g1c(r.x-1, r.y-1) + g1c(r.x+1, r.y-1)
                      - 2.0f*g1c(r.x-1, r.y  ) + 2.0f*g1c(r.x+1, r.y  )
                      - g1c(r.x-1, r.y+1) + g1c(r.x+1, r.y+1);
            Expr gy = - g1c(r.x-1, r.y-1) - 2.0f*g1c(r.x, r.y-1) - g1c(r.x+1, r.y-1)
                      + g1c(r.x-1, r.y+1) + 2.0f*g1c(r.x, r.y+1) + g1c(r.x+1, r.y+1);
            acc() += sqrt(gx*gx + gy*gy);

            Expr n = cast<float>(roi_w) * cast<float>(roi_h);
            score(c0) = acc() / n;

        } else {
            // ── sharpness_mc : std(Lap(pyrDown(ROI))) / mean(pyrDown(ROI)) ───
            // masqué sur les pixels > 30% du pic (portage Preselector._sharpness,
            // voir commentaire en tête de fichier).
            Var xd{"xd"}, yd{"yd"};

            // 1. pyrDown : flou gaussien 5×5 (noyau [1,4,6,4,1]⊗[1,4,6,4,1]/256,
            //    même noyau que le blur WGSL de Multicam) + sous-échantillonnage ×2.
            //    down(xd,yd) lit g1c (déjà repeat_edge) → défini pour tout xd,yd,
            //    pas besoin de boundary condition séparée pour le Laplacien ensuite.
            down = Func("down");
            const float w5[5] = {1.f, 4.f, 6.f, 4.f, 1.f};
            Expr blur_sum = 0.0f;
            for (int dy = -2; dy <= 2; dy++) {
                for (int dx = -2; dx <= 2; dx++) {
                    blur_sum += w5[dx + 2] * w5[dy + 2] *
                                g1c(roi_x0 + 2 * xd + dx, roi_y0 + 2 * yd + dy);
                }
            }
            down(xd, yd) = blur_sum / 256.0f;

            Expr dw = roi_w / 2, dh = roi_h / 2;
            RDom rd(0, dw, 0, dh, "rd");

            // 2. pic (peak) sur le domaine downsamplé — nécessaire avant le
            //    masquage, donc une réduction séparée en amont.
            peak_acc = Func("peak_acc");
            peak_acc() = 0.0f;  // G1 post-BL ≥ 0 → 0 est un minorant sûr
            peak_acc() = max(peak_acc(), down(rd.x, rd.y));

            // 3. Laplacien ksize=1 (noyau 4-voisins [0,1,0;1,-4,1;0,1,0], PAS le
            //    noyau ksize=3 8-voisins de la méthode 1 ci-dessus — cv2.Laplacian
            //    avec ksize=1 utilise explicitement ce noyau plus simple) +
            //    accumulateurs masqués ET non masqués (repli si < 64 px masqués).
            acc2 = Func("acc2");
            acc2() = Tuple(0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f);
            Expr val = down(rd.x, rd.y);
            Expr lap = -4.0f * val + down(rd.x - 1, rd.y) + down(rd.x + 1, rd.y)
                                    + down(rd.x, rd.y - 1) + down(rd.x, rd.y + 1);
            Expr thr = 0.3f * peak_acc();
            Expr m   = select(val > thr, 1.0f, 0.0f);
            acc2() = Tuple(
                acc2()[0] + val * m,   // Σ val   (masqué)
                acc2()[1] + lap * m,   // Σ lap   (masqué)
                acc2()[2] + lap*lap*m, // Σ lap²  (masqué)
                acc2()[3] + m,         // compte  (masqué)
                acc2()[4] + val,       // Σ val   (tout le ROI, repli)
                acc2()[5] + lap,       // Σ lap   (tout le ROI, repli)
                acc2()[6] + lap*lap    // Σ lap²  (tout le ROI, repli)
            );

            Expr n_all    = cast<float>(dw) * cast<float>(dh);
            Expr use_mask = acc2()[3] >= 64.0f;
            Expr cnt_safe = max(acc2()[3], 1.0f);
            Expr mean_v   = select(use_mask, acc2()[0] / cnt_safe, acc2()[4] / n_all);
            Expr mean_l   = select(use_mask, acc2()[1] / cnt_safe, acc2()[5] / n_all);
            Expr mean_l2  = select(use_mask, acc2()[2] / cnt_safe, acc2()[6] / n_all);
            Expr std_l    = sqrt(max(mean_l2 - mean_l * mean_l, 0.0f));

            score(c0) = select(mean_v <= 0.0f, 0.0f, std_l / mean_v);
        }

        score.bound(c0, 0, 1);
    }

    void schedule() {
        // ── Schedule rfactor : vectorisation explicite de la réduction scalaire ──
        //
        // Problème précédent : acc() est scalaire (0 dimensions pures) → Halide
        // ne peut pas appliquer .vectorize() directement sur une RVar de réduction.
        // La vectorisation NEON était déléguée à l'auto-vectoriseur LLVM, qui ne
        // peut pas éliminer la dépendance de portée (acc[t+1] dépend de acc[t]).
        //
        // Solution rfactor : on découpe r.x en groupes de 4 (rxi ∈ [0,4)),
        // puis rfactor(rxi → lane) crée partial(lane) — 4 accumulateurs
        // indépendants qui peuvent être vectorisés en 1 registre NEON 128-bit.
        //
        // Avant : acc()     += expr(r.x, r.y)     [1 lane, dépendance séquentielle]
        // Après : partial(l) += expr(rxo*4+l, r.y) [4 lanes NEON simultanées]
        //         acc()       = Σ partial(l)        [réduction finale 4→1, déroulée]
        //
        // Gain attendu : ×1.5-2 sur la boucle de réduction (ROI 128×128, RPi5).
        // L'entrelacement des 4 accumulateurs supprime la dépendance de portée
        // qui limitait le pipeline FP du Cortex-A76.
        //
        // Buffer intermédiaire partial : 4 floats (ou 8 pour Tuple) = 16-32 B,
        // tient dans L1 → pas de coût mémoire significatif.

        if (method == 4) {
            // ── sharpness_mc : pas de rfactor ici — down() est une passe
            // mémoire-bound (25 lectures/pixel downsamplé, domaine déjà /4 en
            // taille) ; peak_acc et acc2 sont deux réductions séquentielles
            // (la seconde dépend du résultat de la première via le seuil).
            // compute_root simple : LLVM auto-vectorise correctement la
            // boucle down() (pas de dépendance de portée, contrairement aux
            // accumulateurs scalaires des autres méthodes).
            down.compute_root().vectorize(down.args()[0], 8);
            peak_acc.compute_root();
            acc2.compute_root();
            return;
        }

        RVar rxi, rxo;
        Var  lane{"lane"};

        // Découpage r.x → (rxo, rxi) avec rxi ∈ [0, 4)
        // rfactor sur le Stage update(0) → partial(lane)
        acc.update(0).split(r.x, rxo, rxi, 4);
        Func partial = acc.update(0).rfactor(rxi, lane);

        // Initialisation de partial : 4 zéros (ou Tuple(0,0)) en parallèle
        partial.compute_root()
               .vectorize(lane, 4);

        // Mise à jour : lane innermost (NEON), puis rxo, puis r.y
        partial.update(0)
               .reorder(lane, rxo, r.y)
               .vectorize(lane, 4);

        // Réduction finale acc() = Σ partial(lane) : 4 éléments, déroulé par LLVM
        acc.compute_root();
    }
};

HALIDE_REGISTER_GENERATOR(LuckyScore, lucky_score)

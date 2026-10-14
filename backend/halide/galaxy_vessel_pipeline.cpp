/**
 * Halide AOT Generator — réponse Frangi "vessel" galactique, passe fusionnée.
 *
 * Remplace la chaîne numpy de _vessel_response_at_scale + la partie valeurs
 * propres de _hessian_eigenvalues (galaxy_filter.py), qui enchaînait ~10
 * tableaux temporaires (disc, lam1, lam2, Rb, S, exp×2, where×2...) sur des
 * images 1080p — profilé à ~2.1 ms × N échelles × N appels, dominant après
 * l'optimisation du flou. Ici tout est calculé en une passe, chaque pixel
 * dans les registres NEON, sans allocation intermédiaire.
 *
 * Entrées : Lxx, Lyy, Lxy — dérivées 2ndes scale-normalisées (float32 2D),
 *           calculées en amont par cv2.Sobel (déjà rapide, laissé à OpenCV).
 *           beta (anisotropie Frangi), c (normalisation robuste = 0.5×
 *           percentile95(S), calculée côté Python sur un sous-échantillon).
 * Sortie  : response float32 2D ∈ [0,1).
 *
 * Maths (identiques à l'original) :
 *   t    = Lxx + Lyy
 *   disc = sqrt(max((Lxx-Lyy)² + 4·Lxy², 0))
 *   lam1 = (t - disc)/2   (≤ lam2)
 *   lam2 = (t + disc)/2
 *   mask = lam2 < 0        (les deux valeurs propres < 0 → structure brillante)
 *   Rb   = lam1/lam2       (si mask, sinon 1)
 *   S    = sqrt(lam1² + lam2²)
 *   resp = mask ? exp(-Rb²/2β²)·(1 - exp(-S²/2c²)) : 0
 */

#include "Halide.h"
using namespace Halide;

class GalaxyVessel : public Generator<GalaxyVessel> {
public:
    Input<Buffer<float, 2>> Lxx{"Lxx"};
    Input<Buffer<float, 2>> Lyy{"Lyy"};
    Input<Buffer<float, 2>> Lxy{"Lxy"};
    Input<float> beta{"beta"};
    Input<float> c{"c"};
    Output<Buffer<float, 2>> response{"response"};

    Var x{"x"}, y{"y"};

    void generate() {
        Expr lxx = Lxx(x, y), lyy = Lyy(x, y), lxy = Lxy(x, y);
        Expr t = lxx + lyy;
        Expr diff = lxx - lyy;
        Expr disc = sqrt(max(diff * diff + 4.0f * lxy * lxy, 0.0f));
        Expr lam1 = (t - disc) * 0.5f;
        Expr lam2 = (t + disc) * 0.5f;

        Expr mask = lam2 < 0.0f;
        Expr Rb = select(mask, lam1 / (lam2 - 1e-8f), 1.0f);
        Expr S2 = lam1 * lam1 + lam2 * lam2;   // S² (évite un sqrt : S²/(2c²))
        Expr c_safe = max(c, 1e-10f);

        Expr resp = exp(-(Rb * Rb) / (2.0f * beta * beta)) *
                    (1.0f - exp(-S2 / (2.0f * c_safe * c_safe)));
        response(x, y) = select(mask, resp, 0.0f);
    }

    void schedule() {
        // Passe purement élémentaire, memory-bound : parallèle en bandes de
        // lignes, vectorisé en x (NEON 8 float32).
        response.compute_root()
                .parallel(y, 16)
                .vectorize(x, 8);
    }
};

HALIDE_REGISTER_GENERATOR(GalaxyVessel, galaxy_vessel)

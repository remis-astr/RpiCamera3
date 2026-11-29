/**
 * Halide AOT Generators — JSK Live : accumulation RAW et fusion HDR par LUT.
 *
 * La fusion JSK (moyenne pondérée de versions écrêtées à 1, 2, 4… diaphragmes
 * sous la saturation) ne dépend que de la valeur du pixel : c'est une LUT
 * 16 bits → 8 bits, calculée côté Python à chaque réglage. Ces deux passes
 * remplacent les pipelines par nombre de niveaux (jsk_pipeline.cpp) et le
 * numpy mono-cœur : 4 cœurs, une lecture/écriture par pixel.
 *
 * jsk_accum   : out = acc·a + frame·b − old·c   (float32, Bayer)
 *               fenêtre : a=1 b=1 c=1 (old = image qui sort de la fenêtre)
 *               EMA     : a=1−α b=α c=0 ;  cumul : a=1 b=1 c=0
 *               out peut être acc lui-même (opération point à point).
 * jsk_blend   : out = x·a + y·b   (float32) — EMA des traînées, posée sur
 *               l'empilement : ema ← ema·(1−α) + somme·(α/n).
 * jsk_tonemap : out = lut[phase][clamp(acc·scale − black, 0, 65535)]  (uint8, Bayer)
 *               scale = 1/n (moyenne de la fenêtre) ou 1, black en ADU16 ;
 *               une LUT par position Bayer (x&1, y&1) : gains couleur et
 *               contraste y sont intégrés (affines, ils commutent avec le debayer).
 *
 * Compilation : voir Makefile (cibles jsk_accum_hal / jsk_tonemap_hal).
 *
 * Découpe en tranches de 32 lignes en GuardWithIf, jamais ShiftInwards (le
 * défaut) : 1090 (binning) et 2180 (natif) ne sont pas multiples de 32, et
 * ShiftInwards recalcule la dernière tranche en recouvrant la précédente.
 * jsk_accum et jsk_blend écrivent EN PLACE : les ~30 dernières lignes
 * recevaient l'opération deux fois (bande claire variable en bas de l'image
 * JSK, 2026-11-29).
 */

#include "Halide.h"

using namespace Halide;

class JskAccum : public Generator<JskAccum> {
public:
    Input<Buffer<float, 2>>    acc{"acc"};
    Input<Buffer<uint16_t, 2>> frame{"frame"};
    Input<Buffer<uint16_t, 2>> old{"old"};
    Input<float> a{"a"}, b{"b"}, c{"c"};
    Output<Buffer<float, 2>>   out{"out"};

    void generate() {
        Var x("x"), y("y"), yo("yo"), yi("yi");
        out(x, y) = acc(x, y) * a + cast<float>(frame(x, y)) * b - cast<float>(old(x, y)) * c;
        out.split(y, yo, yi, 32, TailStrategy::GuardWithIf).parallel(yo).vectorize(x, 8);
    }
};

class JskTonemap : public Generator<JskTonemap> {
public:
    Input<Buffer<float, 2>>   acc{"acc"};
    Input<Buffer<uint8_t, 2>> lut{"lut"};      // (65536, 4) : phase = (y&1)·2 + (x&1)
    Input<float> scale{"scale"}, black{"black"};
    Output<Buffer<uint8_t, 2>> out{"out"};

    void generate() {
        Var x("x"), y("y"), yo("yo"), yi("yi");
        Expr v = clamp(cast<int32_t>(acc(x, y) * scale - black + 0.5f), 0, 65535);
        out(x, y) = lut(v, (y & 1) * 2 + (x & 1));
        lut.dim(0).set_min(0).set_extent(65536);
        lut.dim(1).set_min(0).set_extent(4);
        out.split(y, yo, yi, 32, TailStrategy::GuardWithIf).parallel(yo).vectorize(x, 8);
    }
};

class JskBlend : public Generator<JskBlend> {
public:
    Input<Buffer<float, 2>> x_in{"x_in"}, y_in{"y_in"};
    Input<float> a{"a"}, b{"b"};
    Output<Buffer<float, 2>> out{"out"};

    void generate() {
        Var x("x"), y("y"), yo("yo"), yi("yi");
        out(x, y) = x_in(x, y) * a + y_in(x, y) * b;
        out.split(y, yo, yi, 32, TailStrategy::GuardWithIf).parallel(yo).vectorize(x, 8);
    }
};

HALIDE_REGISTER_GENERATOR(JskAccum, jsk_accum)
HALIDE_REGISTER_GENERATOR(JskBlend, jsk_blend)
HALIDE_REGISTER_GENERATOR(JskTonemap, jsk_tonemap)

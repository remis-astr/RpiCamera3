#!/usr/bin/env python3
"""Calcule la vidéo du splash (sur un PC : numpy, opencv, scipy, pillow, ffmpeg).

Histoire : mise au point sur une étoile → aigrettes → explosion → M57 → M27
→ nuages de matière → accrétion → Jupiter → « Rpicamera3 ».

Chaque décor est une image HDR calculée ; un même jeu de particules en est
tiré (tirage proportionnel à la lumière) et voyage d'un décor au suivant.

    render_splash.py sortie.mp4 --font Cantarell-Light.otf
    render_splash.py planche.png --font … --sheet 0.3,1.5,2.4,…
"""
import argparse
import subprocess
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

cv2.setNumThreads(1)
W, H, FPS, DUR = 1024, 600, 30, 9.0
CX, CY = 512.0, 262.0
N = 800_000
BOOM = 1.95                      # explosion
# (début, durée) des voyages : étoile→M57, M57→M27, M27→nuages, nuages→Jupiter
MOVES = [(BOOM, 1.35), (3.45, 1.15), (4.75, 1.10), (6.02, 1.48)]
FULL = 7.15                      # la planète pleine prend le relais
TITLE = 7.45
yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)


def sm(a, b, x):
    x = np.clip((x - a) / (b - a), 0, 1)
    return x * x * (3 - 2 * x)


def ease(x):                     # très doux aux deux bouts
    x = np.clip(x, 0, 1)
    return np.clip(x * x * x * (x * (6 * x - 15) + 10), 0, 1)


def fbm(seed, beta=1.7, n=1024):
    """Bruit fractal périodique, moyenne 0, écart-type 1."""
    r = np.random.default_rng(seed)
    f = np.hypot(np.fft.fftfreq(n)[:, None], np.fft.fftfreq(n)[None]) * n
    f[0, 0] = 1
    z = np.fft.ifft2(np.fft.fft2(r.normal(size=(n, n))) * f ** -beta).real
    return ((z - z.mean()) / z.std()).astype(np.float32)


def at(tex, x, y):
    n = tex.shape[0]
    return cv2.remap(tex, np.mod(x, n).astype(np.float32), np.mod(y, n).astype(np.float32),
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)


def ramp(v, stops):
    xs = [s[0] for s in stops]
    return np.stack([np.interp(v, xs, [s[1][c] for s in stops]) for c in range(3)], -1).astype(np.float32)


# ── Décors (RVB HDR) ─────────────────────────────────────────────────────
def rot(deg, cx=CX, cy=CY):
    a = np.radians(deg)
    x, y = xx - cx, yy - cy
    return x * np.cos(a) + y * np.sin(a), -x * np.sin(a) + y * np.cos(a)


def m57():
    u, v = rot(-28)
    n1, n2 = fbm(1, 1.6), fbm(2, 1.3)
    th = np.arctan2(v / 118, u / 158)
    r = np.hypot(u / 158, v / 118) * (1 + 0.035 * at(n1, xx * 1.5, yy * 1.5))
    ring = np.exp(-((r - 0.93) / np.where(r < 0.93, 0.23, 0.16)) ** 2)
    ring *= 0.72 + 0.38 * np.abs(np.sin(th)) ** 1.5
    fil = np.exp(0.33 * at(n2, xx * 2.2, yy * 2.2))
    inner = 0.17 * np.exp(-(r / 0.75) ** 4)
    halo = 0.07 * np.exp(-((r - 1.4) / 0.3) ** 2) * np.exp(0.6 * at(n1, xx * 3, yy * 3))
    d = ring * fil + inner + halo
    col = ramp(r, [(0, (.16, .42, .85)), (.55, (.12, .55, .85)), (.74, (.14, .85, .74)),
                   (.9, (.75, .9, .42)), (1.0, (1, .62, .2)), (1.13, (1, .24, .12)),
                   (1.35, (.75, .08, .16)), (1.8, (.5, .05, .2))])
    return col * d[..., None]


def m27():
    u, v = rot(62)
    n1, n2, n3 = fbm(5, 1.7), fbm(6, 1.35), fbm(7, 2.0)
    R = 176.0
    w1, w3 = at(n1, xx * 1.5, yy * 1.5), at(n3, xx * 1.1, yy * 1.1)
    wob = 1 + .045 * w1 + .05 * w3
    r = np.hypot(u, v) / R * wob
    # trognon de pomme : deux lobes le long de u, taille resserrée, bords fondus
    waist = .34 + .46 * np.abs(u / R) ** 1.1
    av = np.abs(v) / R * wob
    body = 1 / (1 + np.exp((av - waist) / .085)) * (1 - sm(.62, 1.12, r))
    lobe = np.exp(-((r - .80) / .17) ** 2) / (1 + np.exp((av - waist * .95) / .07))
    er = np.hypot(u / (R * .92), v / (R * 1.36)) * wob
    ears = .15 * (1 - sm(.5, 1.12, er)) + .10 * np.exp(-((er - .92) / .12) ** 2) * (1 - sm(.3, .8, np.abs(u) / R))
    fil = np.exp(.38 * at(n2, xx * 2.4, yy * 2.4) + .28 * w1)
    teal, red, blue = (np.array(c, np.float32) for c in ((.13, .78, .74), (1, .20, .13), (.16, .34, .85)))
    img = (body * fil * (.50 + .10 * w3) * (1 - .62 * sm(.45, .95, r)))[..., None] * teal
    img = img + (lobe * fil * .60)[..., None] * (red + .10 * teal)
    img = img + (np.exp(-((av - waist) / .10) ** 2) * (1 - sm(.6, 1.0, r)) * fil * .22)[..., None] * np.float32((1, .6, .3))
    return img + (ears * fil)[..., None] * (blue * .9 + teal * .35 + red * .9 * sm(.75, 1.05, er)[..., None])


def clouds():
    a, b, c = fbm(11, 1.75), fbm(12, 1.6), fbm(13, 1.9)
    wx, wy = xx + 55 * at(a, xx * .8, yy * .8), yy + 55 * at(c, xx * .8, yy * .8)
    ridge = np.exp(-np.abs(at(b, wx * .95, wy * .95)) * 2.1)
    d = np.exp(.75 * at(a, wx * .75 + 300, wy * .75)) * (.22 + 1.1 * ridge ** 2)
    ell = np.hypot((xx - CX) / 470, (yy - 285) / 262) * (1 + .13 * at(c, xx * .6, yy * .6))
    d *= np.exp(-ell ** 2.6) * (1 - .75 * sm(.6, 1.6, at(c, wx * .7 + 500, wy * .7)))
    h = at(c, xx * .7 + 200, yy * .7 + 90)
    col = ramp(h, [(-1.6, (.16, .32, .95)), (-.7, (.2, .72, .88)), (0, (.85, .35, .55)),
                   (.7, (1, .46, .2)), (1.6, (1, .78, .45))])
    edge = np.minimum(np.minimum(xx, W - 1 - xx) / 150, np.minimum(yy, H - 1 - yy) / 110)
    return col * (d * sm(0, 1, edge + .12 * at(a, xx, yy) * sm(0, .4, edge)))[..., None] * .62


BANDS = [(-90, (.40, .37, .36)), (-62, (.52, .47, .44)), (-48, (.66, .58, .50)), (-40, (.80, .72, .62)),
         (-33, (.69, .55, .44)), (-29, (.90, .83, .73)), (-23, (.82, .68, .54)), (-19, (.62, .37, .25)),
         (-14, (.70, .44, .30)), (-9, (.60, .37, .26)), (-6, (.94, .88, .77)), (0, (.97, .92, .82)),
         (5, (.93, .83, .69)), (8, (.58, .34, .23)), (13, (.66, .39, .26)), (17, (.60, .39, .29)),
         (20, (.92, .85, .75)), (27, (.86, .79, .69)), (30, (.70, .57, .47)), (36, (.82, .75, .66)),
         (45, (.64, .57, .51)), (60, (.52, .48, .45)), (90, (.38, .36, .36))]
JR, JY = 148.0, 250.0


def jupiter(spin=0.0):
    ss = 2                        # suréchantillonnage : limbe net
    n = int(JR * 2.2) * ss
    g = (np.mgrid[0:n, 0:n].astype(np.float32) - (n - 1) / 2) / (JR * ss)
    a = np.radians(-4)
    X, Y = g[1] * np.cos(a) + g[0] * np.sin(a), (-g[1] * np.sin(a) + g[0] * np.cos(a)) / .935
    q = X * X + Y * Y
    Z = np.sqrt(np.clip(1 - q, 0, 1))
    lat = np.degrees(np.arcsin(np.clip(-Y, -1, 1)))
    lon = np.degrees(np.arctan2(X, np.maximum(Z, 1e-3))) + spin
    t1, t2 = fbm(21, 1.5), fbm(22, 1.15)
    lx, ly = lon * 5.7, lat * 5.7
    big, fine = at(t1, lx * .55, ly * 2.2), at(t2, lx * 1.3, ly * 3.6)
    shear = np.exp(-((np.abs(lat) - 13) / 16) ** 2)
    L = lat + (.55 + .95 * shear) * big + .40 * fine
    dl, db = lon - 14, lat + 22          # Grande Tache rouge
    sp = np.hypot(dl / 11.5, db / 5.6)
    L = L + 5.5 * np.exp(-((sp - 1.25) / .35) ** 2) * np.sign(db) * .5
    col = ramp(L, BANDS) * (1 + .055 * fine + .035 * big)[..., None]
    swirl = np.sin(6 * sp + np.arctan2(db * 2, dl))
    ho, gr = np.exp(-((sp - 1.28) / .24) ** 2)[..., None], (1 - sm(.75, 1.08, sp))[..., None]
    col = col * (1 - .7 * ho) + .7 * ho * np.array((.93, .87, .78), np.float32)
    col = col * (1 - .92 * gr) + .92 * gr * (np.array((.80, .36, .22), np.float32) * (1 + .07 * swirl)[..., None])
    light = np.clip(X * -.34 + Y * -.12 + Z * .93, 0, 1)
    col = np.clip(col, 0, 1) ** 1.75 * (.04 + 1.12 * light ** .8)[..., None]
    rimc = (sm(.80, 1, np.sqrt(q)) * light)[..., None] * np.array((.10, .13, .20), np.float32)
    mask = np.clip((1 - np.sqrt(q)) * JR * ss + .5, 0, 1)[..., None]
    k = n // ss
    out = cv2.resize(np.concatenate([(col + rimc) * mask, mask], -1), (k, k), interpolation=cv2.INTER_AREA)
    full = np.zeros((H, W, 4), np.float32)
    x0, y0 = int(round(CX - k / 2)), int(round(JY - k / 2))
    full[y0:y0 + k, x0:x0 + k] = out
    return full


# ── Particules ───────────────────────────────────────────────────────────
def particles(img, seed):
    r = np.random.default_rng(seed)
    lum = img.sum(-1).ravel().astype(np.float64)
    cdf = np.cumsum(lum)
    i = np.minimum(np.searchsorted(cdf, (np.arange(N) + r.random(N)) / N * cdf[-1]), lum.size - 1)
    p = np.stack([i % W, i // W], -1) + r.random((N, 2)) - .5
    col = img.reshape(-1, 3)[i] / lum[i, None] * (cdf[-1] / N)
    th = np.arctan2(p[:, 1] - CY, p[:, 0] - CX)
    o = np.argsort((th + r.normal(0, .45, N)) % (2 * np.pi))   # appariement par angle, refermé
    return p[o].astype(np.float32), col[o].astype(np.float32)


class Scene:
    def __init__(self, font):
        r = np.random.default_rng(585)
        imgs = [m57() * 1.15, m27() * 1.05, clouds(), jupiter()[..., :3]]
        self.P = [particles(im, 100 + k) for k, im in enumerate(imgs)]
        self.delay = r.random(N).astype(np.float32)
        self.speed = (r.random(N) ** .5).astype(np.float32)
        self.nx, self.ny = fbm(31, 2.5), fbm(32, 2.5)
        self.stars = np.zeros((H, W, 3), np.float32)
        for _ in range(420):
            x, y, b = r.integers(2, W - 2), r.integers(2, H - 2), r.pareto(1.5) * .25 + .06
            t = r.normal()
            self.stars[y, x] += min(b, 5) * np.array((1 + .16 * t, 1, 1 - .16 * t))
        self.title(font)

    def title(self, font):
        f = ImageFont.truetype(font, 58 * 2)
        text, gap = "Rpicamera3", 15 * 2
        ws = [f.getlength(c) for c in text]
        im = Image.new("L", (W * 2, H * 2))
        d, x = ImageDraw.Draw(im), (W * 2 - sum(ws) - gap * (len(text) - 1)) / 2
        for c, w in zip(text, ws):
            d.text((x, 478 * 2), c, font=f, fill=255, anchor="lm")
            x += w + gap
        self.txt = cv2.resize(np.asarray(im, np.float32) / 255, (W, H), interpolation=cv2.INTER_AREA)

    # Étoiles défocalisées : beignet de Newton (secondaire, araignée, anneaux)
    @staticmethod
    def donut(R):
        n = int(np.ceil(R)) + 3
        g = np.mgrid[-n:n + 1, -n:n + 1].astype(np.float32)
        rr = np.hypot(g[0], g[1])
        k = np.clip(R - rr + .5, 0, 1)
        if R > 4:
            k *= np.clip(rr - .30 * R + .5, 0, 1)
            vane = np.minimum(np.abs(g[0] + g[1]), np.abs(g[0] - g[1])) / 1.414
            k *= 1 - .75 * np.exp(-(vane / (.022 * R + .5)) ** 2) * sm(4, 14, R)
            k *= 1 + .35 * np.cos(rr / R * 26) * sm(.45, 1, rr / R) + .6 * np.exp(-((rr - .95 * R) / (.05 * R + .6)) ** 2)
        return k / k.sum()

    def focus_radius(self, t):
        c = np.clip(t / 1.15, 0, 1)
        return float(58 * (1 - ease(c)) + 5 * np.sin(np.pi * np.clip((t - .95) / .42, 0, 1)) * (t > .95))

    def star_layer(self, t):
        R = self.focus_radius(t)
        sky = self.stars.copy()
        twinkle = 1 + .06 * np.sin(t * 9)
        out = np.zeros_like(sky)
        grow = 1 + .9 * sm(1.45, BOOM, t) ** 2
        fl = 5200 * twinkle * grow * np.array((1, .95, .86), np.float32)
        if t < BOOM + .25:
            if R > .8:
                sky = cv2.filter2D(sky, -1, self.donut(R), borderType=cv2.BORDER_CONSTANT)
                k = self.donut(R)
                n = k.shape[0] // 2
                y, x = int(CY), int(CX)
                out[y - n:y + n + 1, x - n:x + n + 1] += k[..., None] * fl
            near = 1 - sm(0, 9, R)
            if near > 0:
                fade = 1 - sm(BOOM, BOOM + .25, t)
                dx, dy = xx - int(CX), yy - int(CY)
                rr = np.hypot(dx, dy)
                core = 9 * np.exp(-(rr / 2.6) ** 2) + .55 / (1 + (rr / 5) ** 2.4)
                u, v = (dx + dy) / 1.414, (dx - dy) / 1.414
                ln = (34 + 130 * sm(1.0, 1.75, t)) * (1 + .5 * sm(1.7, BOOM, t))
                sp = sum(np.exp(-np.abs(p) / (ln * .42)) * np.exp(-(q / (.9 + np.abs(p) * .004)) ** 2)
                         for p, q in ((u, v), (v, u)))
                # diffraction : légère irisation le long des aigrettes
                far = np.minimum(np.maximum(np.abs(u), np.abs(v)) / ln, 1)[..., None]
                iris = 1 + .45 * np.cos(far * 16 + np.array((0, 2.1, 4.2))) * far
                g = near * fade * grow * twinkle
                out += (g * (core[..., None] * np.array((1, .95, .88)) + 2.6 * sp[..., None] * iris)).astype(np.float32)
        else:
            sky = sky * .85
        dim = 1 - .55 * sm(BOOM, BOOM + .6, t)
        return out + cv2.GaussianBlur(sky, (0, 0), .75) * 2.2 * dim

    def particle_layer(self, t):
        if t < BOOM:
            return None
        seg = 0
        for k, (a, _) in enumerate(MOVES):
            if t >= a:
                seg = k
        a, T = MOVES[seg]
        spread = .30
        s = np.clip((t - a) / T, 0, 1.0) * (1 + spread) - self.delay * spread
        q1, c1 = self.P[seg]
        if seg == 0:                          # explosion : départ du centre
            e = 1 - (1 - np.clip(s + self.delay * spread * .8, 0, 1)) ** (2.2 + 2.2 * self.speed)
            over = 1 + .20 * np.sin(np.pi * np.clip(e, 0, 1)) * (self.speed - .25)
            d = q1 - np.float32((CX, CY))
            p = np.float32((CX, CY)) + d * (e * over)[:, None]
            hot = np.exp(-3.2 * (t - a))
            col = c1 * (1 + 3.5 * hot) * (1 - hot) + hot * c1.sum(1, keepdims=True) * np.float32((.8, .62, .45)) * 1.6
            gain = 1.0
            amp = 16 * np.sin(np.pi * np.clip((t - a) / T, 0, 1))
        else:
            e = ease(s)
            q0, c0 = self.P[seg - 1]
            if seg == 3:                      # accrétion : spirale vers la planète
                ctr = np.float32((CX, JY))
                d0, d1 = q0 - ctr, q1 - ctr
                r0, r1 = np.hypot(*d0.T), np.hypot(*d1.T)
                th0, th1 = np.arctan2(d0[:, 1], d0[:, 0]), np.arctan2(d1[:, 1], d1[:, 0])
                dth = (th1 - th0 + np.pi) % (2 * np.pi) - np.pi
                th = th0 + dth * e + 2.4 * e * (1 - e) * 1.6
                rr = r0 * (1 - e) ** 1.25 + r1 * (1 - (1 - e) ** 1.25)
                flat = 1 - .62 * np.maximum(np.sin(np.pi * e), 0) ** 1.2
                p = ctr + np.stack([rr * np.cos(th), rr * np.sin(th) * flat + .18 * rr * np.cos(th) * (1 - flat)], -1)
                amp = 14 * np.sin(np.pi * np.clip((t - a) / T, 0, 1))
            else:
                p = q0 + (q1 - q0) * e[:, None]
                m = np.sin(np.pi * np.clip(e, 0, 1))
                d = p - np.float32((CX, CY))  # gonflement et léger tournoiement
                ang = (.32 if seg == 1 else -.22) * m
                p = np.float32((CX, CY)) + (1 + .13 * m)[:, None] * np.stack(
                    [d[:, 0] * np.cos(ang) - d[:, 1] * np.sin(ang), d[:, 0] * np.sin(ang) + d[:, 1] * np.cos(ang)], -1)
                amp = 24 * np.sin(np.pi * np.clip((t - a) / T, 0, 1)) ** 1.2
            col = c0 + (c1 - c0) * e[:, None]
            gain = 1.0
        # turbulence + dérive lente permanente
        x, y = p[:, 0].reshape(-1, 1000), p[:, 1].reshape(-1, 1000)   # cv2.remap : < 32768 de côté
        drift = 1.3 + float(amp)
        if seg == 3:
            drift *= 1 - sm(a + T * .6, a + T, t)
        dx, dy = at(self.nx, x * 1.1 + t * 22, y * 1.1).ravel(), at(self.ny, x * 1.1, y * 1.1 - t * 22).ravel()
        X, Y = p[:, 0] + dx * drift, p[:, 1] + dy * drift
        z = 1 + .022 * np.clip((t - a) / 1.4, 0, 1) if seg < 3 else 1.0
        X, Y = CX + (X - CX) * z, CY + (Y - CY) * z
        ok = (X >= 0) & (X < W - 1.01) & (Y >= 0) & (Y < H - 1.01)
        X, Y, C = X[ok], Y[ok], col[ok] * gain
        ix, iy = X.astype(np.int32), Y.astype(np.int32)
        fx, fy = X - ix, Y - iy
        out = np.zeros((H * W, 3), np.float64)
        base = iy * W + ix
        for off, w in ((0, (1 - fx) * (1 - fy)), (1, fx * (1 - fy)), (W, (1 - fx) * fy), (W + 1, fx * fy)):
            for c in range(3):
                out[:, c] += np.bincount(base + off, weights=w * C[:, c], minlength=H * W)
        im = out.reshape(H, W, 3).astype(np.float32)
        peak = 10 + 8 * np.exp(-3 * (t - BOOM))
        im = peak * im / (peak + im)
        return .40 * im + .60 * cv2.GaussianBlur(im, (0, 0), 1.5)

    def frame(self, t):
        img = self.star_layer(t)
        pl = self.particle_layer(t)
        if pl is not None:
            k = 1 - sm(FULL, FULL + .45, t)
            img += pl * k
            # naine blanche au cœur des nébuleuses
            wd = sm(BOOM + .5, BOOM + 1.0, t) * (1 - sm(5.0, 5.6, t))
            img += (wd * 2.2 * np.exp(-(np.hypot(xx - CX, yy - CY) / 1.5) ** 2))[..., None] * np.float32((.85, .95, 1.1))
        if t > BOOM - .05:                    # éclair et onde de choc
            rr = np.hypot(xx - CX, yy - CY)
            f = np.exp(-((t - BOOM - .04) / (.05 if t < BOOM + .04 else .20)) ** 2)
            img += (f * (5 * np.exp(-(rr / 75) ** 1.15) + .07))[..., None] * np.float32((1, .95, .9))
            w = max(0.0, t - BOOM)
            for c, sh in enumerate((1.0, .985, .965)):
                img[..., c] += .8 * np.exp(-w * 3.4) * np.exp(-((rr - 900 * w ** .75 * sh) / (9 + 40 * w)) ** 2) * (w > .02)
        if t > FULL:
            k = sm(FULL, FULL + .45, t)
            j = jupiter(spin=(t - DUR) * 5)
            img = img * (1 - k * j[..., 3:]) + k * j[..., :3] * 1.25
        if t > TITLE:
            x0 = 180 + 760 * ease((t - TITLE) / 1.0)
            rev = 1 - sm(x0 - 90, x0, xx)
            sweep = np.exp(-((xx - x0 + 40) / 55) ** 2) * (1 - sm(TITLE + .75, TITLE + 1.1, t))
            glow = cv2.GaussianBlur(self.txt, (0, 0), 9)
            img += (self.txt * rev * (1.5 + 2.5 * sweep))[..., None] * np.float32((1, .93, .84))
            img += (glow * rev * (.30 + .9 * sweep))[..., None] * np.float32((1, .55, .28))
        # halos, ton, vignettage
        hi = np.minimum(img, 14)
        s = cv2.resize(hi, (W // 4, H // 4), interpolation=cv2.INTER_AREA)
        b = .55 * cv2.GaussianBlur(s, (0, 0), 1.6) + .30 * cv2.GaussianBlur(s, (0, 0), 6) + .15 * cv2.GaussianBlur(s, (0, 0), 20)
        img = img + .26 * cv2.resize(b, (W, H), interpolation=cv2.INTER_CUBIC)
        img = img * (1 - .30 * sm(.55, 1.15, np.hypot((xx - CX) / 560, (yy - 300) / 340)))[..., None]
        out = 1 - np.exp(-1.15 * np.maximum(img, 0))
        out = out ** (1 / 1.75)
        out = out * sm(-.02, .22, t) + np.float32((.004, .005, .010))
        out += np.random.default_rng(int(t * 1000)).normal(0, .0035, (H, W, 1))   # trame anti-bandes
        return (np.clip(out, 0, 1) * 255 + .5).astype(np.uint8)


_scene = None


def _init(font):
    global _scene
    _scene = Scene(font)


def _work(t):
    return _scene.frame(t).tobytes()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--font", required=True)
    ap.add_argument("--sheet")
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()
    ts = [float(x) for x in a.sheet.split(",")] if a.sheet else [i / FPS for i in range(int(DUR * FPS))]
    with ProcessPoolExecutor(a.jobs, initializer=_init, initargs=(a.font,)) as ex:
        frames = ex.map(_work, ts)
        if a.sheet:
            ims = [np.frombuffer(f, np.uint8).reshape(H, W, 3) for f in frames]
            while len(ims) % 3:
                ims.append(np.zeros_like(ims[0]))
            rows = [np.hstack(ims[i:i + 3]) for i in range(0, len(ims), 3)]
            Image.fromarray(np.vstack(rows)).resize((1536, 300 * len(rows)), Image.LANCZOS).save(a.out)
            return
        ff = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
                               "-r", str(FPS), "-i", "-", "-vf", "scale=out_color_matrix=bt709:out_range=tv",
                               "-c:v", "libx264", "-preset", "veryslow", "-crf", "18",
                               "-tune", "fastdecode", "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-g", "30",
                               "-movflags", "+faststart", a.out], stdin=subprocess.PIPE)
        for f in frames:
            ff.stdin.write(f)
        ff.stdin.close()
        ff.wait()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Splash de démarrage Rpicamera3 — affiché jusqu'à l'ouverture du kiosk.

Tout est dessiné au code (pas d'image) : ciel étoilé, une étoile défocalisée
(beignet de Newton avec l'ombre du secondaire et de l'araignée) qui fait sa
mise au point, un train Starlink qui passe, un télescope sur sa colline et un
journal de démarrage pas très sérieux. L'histoire dure DURATION (8 s), puis
l'image reste figée sur l'étoile nette. Palette « lampe rouge »
pour ne pas éblouir l'astronome.

Fermé par start_rpicamera3.sh (SIGTERM). Aperçu sans écran :
    rpicamera3_splash.py --snapshot out.png --at 4.2
"""
import math
import os
import random
import signal
import sys
import time

PID_FILE = '/tmp/sinok_splash.pid'   # nom historique, lu par d'anciens scripts
W, H = 1024, 600
FPS = 30

FONT_TITLE = '/usr/share/fonts/opentype/cantarell/Cantarell-ExtraBold.otf'
FONT_LIGHT = '/usr/share/fonts/opentype/cantarell/Cantarell-Light.otf'
FONT_MONO = '/usr/share/texmf/fonts/opentype/public/lm/lmmono10-regular.otf'
FONT_FALLBACK = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf'

INK = (236, 228, 214)        # blanc chaud
RED = (214, 52, 44)          # lampe frontale
RED_DIM = (128, 46, 40)
RED_FAINT = (92, 38, 34)

LOG = [
    "Réveil de l'IMX585",
    "Refroidissement du capteur (à température ambiante, comme d'hab)",
    "Demande polie aux nuages de se pousser",
    "Recherche de la Polaire… ah non, c'est un avion",
    "Calibration des darks (dans le noir, forcément)",
    "Empilement de 10 000 Saturne",
    "Mise au point… presque… presque…",
]
DURATION = 8.0               # s : toute l'histoire, puis on reste sur l'étoile nette
LINE_PERIOD = DURATION / len(LOG)
FOCUS_TIME = 6.0             # s pour passer du beignet à l'étoile nette


def font(path, size):
    import pygame
    try:
        return pygame.font.Font(path, size)
    except Exception:
        return pygame.font.Font(FONT_FALLBACK, size)


class Splash:
    def __init__(self, screen):
        import pygame
        self.pg = pygame
        self.screen = screen
        global W, H
        W, H = screen.get_size()
        rnd = random.Random(585)

        self.f_title = font(FONT_TITLE, int(H * 0.13))
        self.f_sub = font(FONT_LIGHT, int(H * 0.034))
        self.f_mono = font(FONT_MONO, int(H * 0.031))
        self.f_tiny = font(FONT_MONO, int(H * 0.026))

        self.horizon = int(H * 0.86)
        self.sky = self._sky()
        self.hill = self._hill(rnd)
        self.stars = [(rnd.uniform(0, W), rnd.uniform(0, self.horizon - 10) ** 1.0,
                       rnd.choice((1, 1, 1, 1, 2)), rnd.uniform(0.25, 1.0),
                       rnd.uniform(0.6, 2.4), rnd.uniform(0, 6.28))
                      for _ in range(int(W * H / 2600))]
        self.star_pos = (int(W * 0.70), int(H * 0.30))
        self.scope = (int(W * 0.86), self.horizon - int(H * 0.035))

    # -- décor fixe -----------------------------------------------------
    def _sky(self):
        surf = self.pg.Surface((W, H))
        top, bottom = (4, 6, 12), (18, 20, 34)
        for y in range(H):
            k = min(1.0, y / self.horizon) ** 2.2
            surf.fill([int(a + (b - a) * k) for a, b in zip(top, bottom)], (0, y, W, 1))
        return surf

    def _hill(self, rnd):
        pts = [(0, H)]
        bumps = [(rnd.uniform(0.3, 1.3), rnd.uniform(0, 6.28)) for _ in range(3)]
        for x in range(0, W + 8, 8):
            y = self.horizon + sum(math.sin(x / W * 6.28 * f + p) * H * 0.022
                                   for f, p in bumps)
            # replat sous le télescope
            d = abs(x - W * 0.86) / (W * 0.08)
            if d < 1:
                y = y * d + (self.horizon - H * 0.004) * (1 - d)
            pts.append((x, y))
        pts.append((W, H))
        return pts

    # -- éléments animés ---------------------------------------------------
    def _focus_radius(self, t):
        """Rayon du beignet : défocalisé → net, puis on n'y touche plus."""
        c = min(1.0, t / FOCUS_TIME)            # on tourne le porte-oculaire
        k = 1 - (1 - c) ** 3
        r = 58 * (1 - k) + 3 * math.sin(c * 22) * (1 - k)  # on dépasse, on revient
        return max(0.0, r)

    def _draw_star(self, t):
        pg = self.pg
        cx, cy = self.star_pos
        r = self._focus_radius(t)
        if r > 2.5:
            size = int(r * 2 + 8)
            s = pg.Surface((size, size), pg.SRCALPHA)
            c = size // 2
            alpha = int(max(40, min(230, 230 * (10 / r) ** 0.8)))
            pg.draw.circle(s, (255, 236, 214, alpha), (c, c), int(r))
            for k in (0.92, 0.72):               # anneaux de diffraction
                pg.draw.circle(s, (255, 244, 230, min(255, alpha + 40)),
                               (c, c), int(r * k), 1)
            # ombre du secondaire + araignée (Newton) : on efface l'alpha
            pg.draw.circle(s, (0, 0, 0, 0), (c, c), int(r * 0.34))
            for a in (0.0, math.pi / 2):
                dx, dy = math.cos(a) * r, math.sin(a) * r
                pg.draw.line(s, (0, 0, 0, 0), (c - dx, c - dy), (c + dx, c + dy),
                             max(1, int(r / 18)))
            self.screen.blit(s, (cx - c, cy - c))
        else:
            glow = pg.Surface((60, 60), pg.SRCALPHA)
            for rr, a in ((14, 18), (8, 40), (4, 120), (2, 255)):
                pg.draw.circle(glow, (255, 240, 222, a), (30, 30), rr)
            self.screen.blit(glow, (cx - 30, cy - 30))
            # aigrettes de l'araignée, qui scintillent un peu
            L = 46 + 6 * math.sin(t * 9)
            for a in (math.pi / 4, 3 * math.pi / 4):
                for sgn in (-1, 1):
                    for i in range(12):
                        f0, f1 = i / 12, (i + 1) / 12
                        v = (1 - f0) ** 2      # s'éteint vers le bout
                        col = (int(255 * v), int(240 * v), int(222 * v))
                        p0 = (cx + sgn * math.cos(a) * L * f0, cy + sgn * math.sin(a) * L * f0)
                        p1 = (cx + sgn * math.cos(a) * L * f1, cy + sgn * math.sin(a) * L * f1)
                        pg.draw.aaline(self.screen, col, p0, p1)

        # lecture de la FWHM façon aide à la mise au point
        fwhm = 1.8 + r * 0.24
        txt = f"FWHM {fwhm:4.1f}\""
        col = INK if r <= 2.5 else RED_DIM
        surf = self.f_tiny.render(txt + ("  net !" if r <= 2.5 else ""), True, col)
        self.screen.blit(surf, (cx + 60, cy - surf.get_height() // 2))

    def _draw_starlink(self, t):
        start, dur = 1.5, 4.5                   # un seul passage
        c = t - start
        if not 0 <= c <= dur:
            return
        k = c / dur
        x0, y0, x1, y1 = -40, H * 0.10, W + 40, H * 0.42
        for i in range(14):
            kk = k - i * 0.018
            if 0 <= kk <= 1:
                x = x0 + (x1 - x0) * kk
                y = y0 + (y1 - y0) * kk
                v = int(170 * math.sin(math.pi * kk))
                self.pg.draw.circle(self.screen, (v, v, int(v * 0.95)), (int(x), int(y)), 1)

    def _draw_scope(self, t):
        pg = self.pg
        bx, by = self.scope
        dark = (8, 9, 14)
        # trépied
        top = (bx, by - 40)
        for dx in (-22, 3, 24):
            pg.draw.line(self.screen, dark, top, (bx + dx, by + 6), 3)
        # tube pointé vers l'étoile
        sx, sy = self.star_pos
        a = math.atan2(sy - top[1], sx - top[0])
        L, Wd = 96, 17
        ux, uy = math.cos(a), math.sin(a)
        nx, ny = -uy, ux
        back = (top[0] - ux * 26, top[1] - uy * 26)
        front = (back[0] + ux * L, back[1] + uy * L)
        poly = [(back[0] + nx * Wd / 2, back[1] + ny * Wd / 2),
                (front[0] + nx * Wd / 2, front[1] + ny * Wd / 2),
                (front[0] - nx * Wd / 2, front[1] - ny * Wd / 2),
                (back[0] - nx * Wd / 2, back[1] - ny * Wd / 2)]
        pg.draw.polygon(self.screen, dark, poly)
        # pare-buée, un poil plus large que le tube
        dew = (front[0] - ux * 18, front[1] - uy * 18)
        pg.draw.line(self.screen, dark, dew, front, Wd + 5)
        # le Raspberry Pi au pied du trépied, LED qui clignote
        pg.draw.rect(self.screen, dark, (bx - 50, by - 2, 22, 12))
        if int(t * 2.5) % 2 == 0:
            pg.draw.circle(self.screen, RED, (bx - 32, by + 2), 2)

    def _draw_text(self, t):
        pg = self.pg
        x = int(W * 0.065)
        y = int(H * 0.25)
        a = self.f_title.render("rpicamera", True, INK)
        b = self.f_title.render("3", True, RED)
        self.screen.blit(a, (x, y))
        self.screen.blit(b, (x + a.get_width() + 4, y))
        sub = self.f_sub.render("IMX585 · planétaire · lune · ciel profond · allsky",
                                True, (150, 140, 132))
        self.screen.blit(sub, (x + 4, y + a.get_height() + 2))

        # journal : lignes terminées en rouge sombre, ligne courante tapée
        n = min(int(t / LINE_PERIOD), len(LOG) - 1)
        if t >= DURATION:
            frac = 1.0
        else:
            frac = (t % LINE_PERIOD) / LINE_PERIOD
        ly = int(H * 0.58)
        lh = int(self.f_mono.get_height() * 1.25)
        for j, idx in enumerate(range(max(0, n - 3), n + 1)):
            msg = LOG[idx % len(LOG)]
            current = idx == n
            if current:
                shown = msg[:int(len(msg) * min(1.0, frac / 0.6))]
                cursor = "_" if int(t * 3) % 2 == 0 else " "
                surf = self.f_mono.render("> " + shown + cursor, True, RED)
            else:
                age = n - idx
                col = RED_DIM if age == 1 else RED_FAINT
                surf = self.f_mono.render("  " + msg + "  [ok]", True, col)
            self.screen.blit(surf, (x, ly + j * lh))

    # -----------------------------------------------------------------------
    def draw(self, t):
        pg = self.pg
        self.screen.blit(self.sky, (0, 0))
        for sx, sy, size, b, f, p in self.stars:
            v = b * (0.75 + 0.25 * math.sin(t * f + p))
            c = (int(225 * v), int(222 * v), int(235 * v))
            if size == 1:
                self.screen.set_at((int(sx), int(sy)), c)
            else:
                pg.draw.circle(self.screen, c, (int(sx), int(sy)), 1)
        self._draw_starlink(t)
        self._draw_star(t)
        pg.draw.polygon(self.screen, (6, 7, 11), self.hill)
        self._draw_scope(t)
        self._draw_text(t)


def snapshot(path, at):
    os.environ['SDL_VIDEODRIVER'] = 'dummy'
    import pygame
    pygame.init()
    screen = pygame.Surface((W, H))
    Splash(screen).draw(at)
    pygame.image.save(screen, path)


def main():
    if '--snapshot' in sys.argv:
        i = sys.argv.index('--snapshot')
        at = float(sys.argv[sys.argv.index('--at') + 1]) if '--at' in sys.argv else 4.0
        snapshot(sys.argv[i + 1], at)
        return

    with open(PID_FILE, 'w') as f:
        f.write(str(os.getpid()))

    def cleanup():
        try:
            os.remove(PID_FILE)
        except OSError:
            pass

    # Wayland natif quand il est là : labwc ne démarre XWayland qu'à la
    # première fenêtre X11, ce qui retardait l'ancien splash de plusieurs s.
    run = os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    if os.path.exists(os.path.join(run, 'wayland-0')):
        os.environ.setdefault('WAYLAND_DISPLAY', 'wayland-0')
        os.environ.setdefault('SDL_VIDEODRIVER', 'wayland')
    # Identifiant de fenêtre visé par la règle labwc « toujours au premier
    # plan » (~/.config/labwc/rc.xml) : une invite du trousseau ouverte au
    # même moment passe derrière au lieu de masquer le splash.
    os.environ.setdefault('SDL_VIDEO_WAYLAND_WMCLASS', 'rpicamera3-splash')
    os.environ.setdefault('SDL_VIDEO_X11_WMCLASS', 'rpicamera3-splash')

    import pygame
    screen = None
    for _ in range(40):
        try:
            pygame.init()
            screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
            break
        except Exception:
            pygame.quit()
            if os.environ.get('SDL_VIDEODRIVER') == 'wayland':
                os.environ['SDL_VIDEODRIVER'] = 'x11'
            time.sleep(0.5)
    if screen is None:
        cleanup()
        sys.exit(1)

    pygame.mouse.set_visible(False)
    pygame.display.set_caption('Rpicamera3')

    def stop(*_):
        cleanup()
        pygame.quit()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    splash = Splash(screen)
    clock = pygame.time.Clock()
    t0 = time.monotonic()
    while True:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                stop()
        splash.draw(time.monotonic() - t0)
        pygame.display.flip()
        clock.tick(FPS)


if __name__ == '__main__':
    main()

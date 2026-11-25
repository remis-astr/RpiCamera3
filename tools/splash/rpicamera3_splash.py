#!/usr/bin/env python3
"""Splash de démarrage Rpicamera3 — affiché jusqu'à l'ouverture du kiosk.

Lit rpicamera3_splash.mp4 (9 s, calculée par render_splash.py : mise au point,
étoile, M57, M27, nuages, Jupiter, « Rpicamera3 ») puis garde la dernière
image. Le rythme suit l'horloge : sur un Pi chargé, des images sautent mais la
durée ne change pas.

Fermé par start_rpicamera3.sh (SIGTERM).
"""
import os
import signal
import sys
import time

PID_FILE = '/tmp/sinok_splash.pid'   # nom historique, lu par d'anciens scripts
VIDEO = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'rpicamera3_splash.mp4')


class Player:
    def __init__(self, pg, screen):
        import cv2
        self.cv2, self.pg, self.screen = cv2, pg, screen
        self.cap = cv2.VideoCapture(VIDEO)
        self.fps = self.cap.get(cv2.CAP_PROP_FPS)
        if not self.cap.isOpened() or self.fps <= 0:
            raise RuntimeError(f'vidéo illisible : {VIDEO}')
        w = self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)
        h = self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
        sw, sh = screen.get_size()
        k = min(sw / w, sh / h)         # entière, centrée, proportions gardées
        self.size = (round(w * k), round(h * k))
        self.pos = ((sw - self.size[0]) // 2, (sh - self.size[1]) // 2)
        self.index = -1                 # dernière image affichée
        self.done = False

    def show(self, t):
        """Affiche l'image de l'instant t ; True si l'écran a changé."""
        want = int(t * self.fps)
        if self.done or want <= self.index:
            return False
        grabbed = False
        while self.index < want:        # images en retard : décodées, pas affichées
            if not self.cap.grab():
                self.done = True
                break
            grabbed = True
            self.index += 1
        ok, img = self.cap.retrieve() if grabbed else (False, None)
        if not ok:
            return False
        if (img.shape[1], img.shape[0]) != self.size:
            img = self.cv2.resize(img, self.size, interpolation=self.cv2.INTER_LINEAR)
        rgb = self.cv2.cvtColor(img, self.cv2.COLOR_BGR2RGB)
        surf = self.pg.image.frombuffer(rgb.tobytes(), self.size, 'RGB')
        self.screen.blit(surf, self.pos)
        return True


def main():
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

    try:
        player = Player(pygame, screen)
    except Exception as exc:            # vidéo illisible : écran noir, jamais de boucle
        print('splash :', exc, file=sys.stderr)
        player = None
    clock = pygame.time.Clock()
    os.utime(PID_FILE)      # début réel de la vidéo : start_rpicamera3.sh compte à partir d'ici
    t0 = time.monotonic()
    while True:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                stop()
        if player is not None and player.show(time.monotonic() - t0):
            pygame.display.flip()
        clock.tick(60 if player is not None and not player.done else 10)


if __name__ == '__main__':
    main()

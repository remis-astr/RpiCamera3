"""Moteur Lucky Stack RAW — orchestration score + alignement + stacking.

Pipeline, par frame entrante :
  RAW u16 → BL subtract + G1 (Halide) → score netteté (Halide, pyrDown+Lap
  masqué) → pool des meilleures frames (min-heap, taille bornée)

Deux façons de remplir et d'empiler le pool :
  - élite (défaut, planètes) : le pool garde les N meilleures images de toute
    la session ; chaque stack les ré-empile (comme AutoStakkert sur une vidéo) ;
  - cumul (Lune, Soleil, longues sessions) : par lot de N images, le pool garde
    les K % meilleures, les empile, puis le stack du lot est recalé sur celui
    du premier lot (corrélation de phase) et ajouté à une somme pondérée par
    la netteté moyenne du lot — autant d'images que voulu, mémoire bornée,
    jusqu'à l'arrêt (repris du mode « ring » de Rpicamera2, lucky_raw.py).

Au moment de produire un stack (d'un pool ou d'un lot) :
  référence = meilleure frame du pool
  → grille d'AP sur G1 référence, filtrage par contraste
  → par frame du pool : alignement NCC multi-points (Halide) sur G1
  → champ de déplacement dense (IDW)
  → warp sub-pixel des 4 plans couleur Bayer (pas de la mosaïque entière —
    voir bayer_planes.py) + accumulation pondérée (poids = score frame)
  → recomposition Bayer → débayérisation unique (Halide)
"""
from __future__ import annotations

import heapq
import logging
import threading
import time
from dataclasses import dataclass, field

import cv2
import numpy as np

from backend.modes.lucky_stack import align, ap_grid, halide_bindings as hb
from backend.modes.lucky_stack.bayer_planes import merge_rggb, split_rggb
from backend.modes.lucky_stack.displacement_field import DisplacementFieldBuilder

log = logging.getLogger(__name__)


def estimate_black_level(raw_u16: np.ndarray, bl_scale: float = 16.0,
                          max_bl_native: float | None = None) -> tuple[float, float, float, float]:
    """BL par sous-canal, percentile 5% (robuste astro) — porté de
    _estimate_bl_auto (lucky_raw.py). Retourne (bl_r, bl_g1, bl_g2, bl_b)
    exprimé dans l'échelle NATIVE de la source (celle attendue par
    raw_preprocess avant multiplication par bl_scale).

    `bl_scale` : facteur d'échelle entre les valeurs brutes de `raw_u16`
    et l'ADU natif — 16.0 pour notre capteur pré-décalé MSB, 1.0 pour un
    SER externe non décalé (voir raw_preprocess). `max_bl_native` plafonne
    l'estimation (anti-aberration) ; défaut = 1.3× le BL nominal IMX585
    (256 ADU) ramené à l'échelle, ou pas de plafond si bl_scale == 1."""
    if max_bl_native is None:
        max_bl_native = 256.0 * 1.3 if bl_scale >= 16.0 else float("inf")
    out = []
    for sy, sx in [(0, 0), (0, 1), (1, 0), (1, 1)]:
        sub = raw_u16[sy::2, sx::2].ravel()
        k = max(0, int(0.05 * sub.size) - 1)
        p5 = float(np.partition(sub, k)[k])
        bl = max(0.0, (p5 / bl_scale) - 1.0)
        out.append(min(bl, max_bl_native))
    return tuple(out)


def disc_center(g1: np.ndarray) -> tuple[float, float] | None:
    """Barycentre du disque planétaire (plan vert, demi-résolution) : pixels
    > 30 % du max après lissage — comme le recentrage de Multicam
    (stacker.js). None si le disque touche le bord (barycentre faussé) ou
    s'il n'y a pas de disque net (Lune/Soleil en gros plan)."""
    small = cv2.GaussianBlur(g1, (0, 0), 2.0)
    peak = float(small.max())
    if peak <= 0:
        return None
    mask = small > 0.3 * peak
    if mask[0, :].any() or mask[-1, :].any() or mask[:, 0].any() or mask[:, -1].any():
        return None
    m = cv2.moments(mask.astype(np.uint8), binaryImage=True)
    if m["m00"] < 64:
        return None
    return m["m10"] / m["m00"], m["m01"] / m["m00"]


@dataclass
class StackResult:
    rgb: np.ndarray             # float32 (H,W,3) [0,65535]
    n_frames: int
    n_aps: int
    mean_quality: float
    elapsed_ms: float
    recenter: str = ""          # recentrage utilisé : disque, surface, mixte


@dataclass
class _PoolEntry:
    """Image du pool, stockée en uint16 (valeur × LuckyStackRawEngine._q,
    pleine échelle de la source ramenée à 65535) : deux fois moins de mémoire
    que le float32 d'origine, pour une erreur ≤ 0,5/65535 de la pleine
    échelle. Mesuré : ~12 Mo par image 1080p en float32 → 5 Mo."""
    score: float
    counter: int
    bayer_q: np.ndarray | None = field(repr=False)   # Bayer BL-soustrait (sinon None)
    g1_q: np.ndarray = field(repr=False)             # plan vert demi-résolution
    center: tuple[float, float] | None = None   # barycentre du disque (plan G1)
    rgb_q: np.ndarray | None = field(default=None, repr=False)   # source RGB (sinon Bayer)

    def __lt__(self, other: "_PoolEntry") -> bool:
        return self.score < other.score


class LuckyStackRawEngine:
    def __init__(self,
                 patch_size: int = ap_grid.PATCH_SIZE,
                 search_radius: int = 16,
                 buffer_size: int = 20,
                 min_ap_quality: float = 0.3,
                 bit_depth: int = 12,
                 bl_scale: float = 16.0,
                 align_backend: str = "cv2",
                 cumulative: bool = False,
                 keep_percent: float = 20.0,
                 max_ap_shift: float = 3.0,
                 align_enabled: bool = True,
                 target: str = "auto") -> None:
        """`bit_depth` + `bl_scale` décrivent la source : notre capteur
        (12 bits, pré-décalé MSB ×16 par picamera2) = valeurs par défaut ;
        un SER externe non décalé = bit_depth réel du fichier + bl_scale=1.0
        (voir halide_bindings.raw_preprocess). full_scale est l'amplitude
        max des données telles qu'elles arrivent en entrée, qui sert de
        référence au filtre de contraste des AP (ap_grid.filter_by_quality).

        `align_backend` : "cv2" (défaut, 2.5× plus rapide à qualité de stack
        égale) ou "halide" — voir align.py.

        `cumulative` : `buffer_size` devient la taille d'un lot, dont le pool
        ne garde que `keep_percent` % (voir flush_batch).

        `target` (recentrage de chaque image avant les AP, comme Multicam) :
        "disc" = planète entière, barycentre du disque ; "surface" = Lune ou
        Soleil en gros plan, corrélation de phase avec la référence (la
        dérive du suivi est rattrapée quelle que soit son amplitude) ;
        "auto" = barycentre si un disque entier est détecté sur les deux
        images, sinon corrélation de phase."""
        self.patch_size = patch_size
        self.search_radius = search_radius
        # Écart max (px demi-résolution) d'un vecteur d'AP au déplacement
        # médian de l'image : au-delà c'est un faux appariement, pas de la
        # turbulence (0 = pas de rejet)
        self.max_ap_shift = float(max_ap_shift)
        self.align_enabled = bool(align_enabled)   # False : ni AP ni recalage des lots
        self.target = target if target in ("auto", "disc", "surface") else "auto"
        self._pc_window: np.ndarray | None = None   # fenêtre de Hann (corrélation de phase)
        self._pc_ref: np.ndarray | None = None      # référence réduite (corrélation de phase)
        self._pc_ref_key = -1
        self._last_recenter = ""
        self.cumulative = bool(cumulative)
        self.keep_percent = float(keep_percent)
        self.batch_size = int(buffer_size)
        if self.cumulative:
            buffer_size = max(2, round(buffer_size * self.keep_percent / 100.0))
        self.buffer_size = buffer_size
        self.min_ap_quality = min_ap_quality
        self.bl_scale = bl_scale
        self.full_scale = float((2 ** bit_depth - 1) * bl_scale)
        self._q = 65535.0 / self.full_scale   # facteur de stockage uint16 du pool
        self.requested_buffer = buffer_size
        self.memory_capped = False            # pool réduit faute de mémoire
        self._mem_cap: int | None = None      # plafond mémoire (fixé au 1er ajout)
        self._align = align.get_aligner(align_backend)

        self._lock = threading.Lock()
        self._heap: list[_PoolEntry] = []
        self._counter = 0
        self._batch_seen = 0          # images vues dans le lot en cours (cumul)
        self._reset_cumul()
        self._bl: tuple[float, float, float, float] | None = None
        self._bl_age = 0

        self.tested = 0
        self.accepted = 0

    # ── Stockage compact du pool ─────────────────────────────────────────
    def _pack(self, a: np.ndarray) -> np.ndarray:
        return np.clip(np.rint(a * self._q), 0, 65535).astype(np.uint16)

    def _unpack(self, q: np.ndarray) -> np.ndarray:
        return q.astype(np.float32) * np.float32(1.0 / self._q)

    def _cap_to_memory(self, entry_bytes: int) -> None:
        """Au premier ajout : borne la taille du pool à 40 % de la mémoire
        disponible (le Pi 5 n'a que 4 Go ; un pool de 500 images 4K
        demandait plus de 10 Go)."""
        try:
            avail = next(int(l.split()[1]) * 1024 for l in open("/proc/meminfo")
                         if l.startswith("MemAvailable:"))
        except (OSError, StopIteration):
            return
        cap = max(5, int(0.4 * avail / max(entry_bytes, 1)))
        self._mem_cap = cap
        if self.buffer_size > cap:
            log.warning("[LuckyStackRaw] pool limité à %d images (%d demandées) : %.0f Mo disponibles",
                        cap, self.buffer_size, avail / 1e6)
            self.buffer_size = cap
            self.memory_capped = True

    # ── Ingestion ─────────────────────────────────────────────────────────

    def add_frame(self, raw_u16: np.ndarray) -> float:
        """BL-soustrait, score, insère dans le pool si assez bon. Retourne
        le score (même si la frame n'est pas retenue)."""
        if self._bl is None or self._bl_age >= 30:
            self._bl = estimate_black_level(raw_u16, self.bl_scale)
            self._bl_age = 0
        else:
            self._bl_age += 1
        bl_r, bl_g1, bl_g2, bl_b = self._bl

        bayer_bl, g1 = hb.raw_preprocess(raw_u16, bl_r, bl_g1, bl_g2, bl_b, self.bl_scale)
        score = hb.sharpness_mc(g1)

        with self._lock:
            if self._heap and self._heap[0].rgb_q is not None:
                self._heap.clear()   # pool RGB précédent : on ne mélange pas
            if self.tested == 0:
                self._cap_to_memory(bayer_bl.size * 2 + g1.size * 2)
            self.tested += 1
            self._batch_seen += 1
            if len(self._heap) >= self.buffer_size and score <= self._heap[0].score:
                return score   # pas retenue : rien à stocker
            entry = _PoolEntry(score, self._counter, self._pack(bayer_bl), self._pack(g1),
                               disc_center(g1))
            if len(self._heap) < self.buffer_size:
                heapq.heappush(self._heap, entry)
                self._counter += 1
                self.accepted += 1
            elif score > self._heap[0].score:
                heapq.heapreplace(self._heap, entry)
                self._counter += 1
                self.accepted += 1
        return score

    def add_rgb_frame(self, rgb: np.ndarray) -> float:
        """Frame déjà débayérisée (SER couleur, ex. enregistrements
        Rpicamera2) : score et alignement sur le vert ramené à la
        demi-résolution — même échelle que le plan G1 du chemin Bayer, donc
        même grille d'AP et même rayon de recherche ; le warp se fait ensuite
        sur les 3 canaux pleine résolution (build_stack). Fond (percentile 5
        par canal) retiré comme le niveau de noir du chemin RAW."""
        rgb = rgb.astype(np.float32)
        if self._bl is None or self._bl_age >= 30:
            self._bl = tuple(float(np.percentile(rgb[::4, ::4, c], 5)) for c in range(3))
            self._bl_age = 0
        else:
            self._bl_age += 1
        rgb = np.maximum(rgb - np.array(self._bl[:3], dtype=np.float32), 0.0)
        h, w = rgb.shape[:2]
        g1 = cv2.resize(rgb[:, :, 1], (w // 2, h // 2), interpolation=cv2.INTER_AREA)
        score = hb.sharpness_mc(np.ascontiguousarray(g1))
        with self._lock:
            if self._heap and self._heap[0].rgb_q is None:
                self._heap.clear()   # pool Bayer précédent : on ne mélange pas
            if self.tested == 0:
                self._cap_to_memory(rgb.size * 2 + g1.size * 2)
            self.tested += 1
            self._batch_seen += 1
            if len(self._heap) >= self.buffer_size and score <= self._heap[0].score:
                return score
            entry = _PoolEntry(score, self._counter, None, self._pack(g1), disc_center(g1),
                               self._pack(rgb))
            if len(self._heap) < self.buffer_size:
                heapq.heappush(self._heap, entry)
                self._counter += 1
                self.accepted += 1
            elif score > self._heap[0].score:
                heapq.heapreplace(self._heap, entry)
                self._counter += 1
                self.accepted += 1
        return score

    @property
    def pool_size(self) -> int:
        with self._lock:
            return len(self._heap)

    def ready(self, min_frames: int = 5) -> bool:
        return self.pool_size >= min(min_frames, self.buffer_size)

    def clear(self) -> None:
        with self._lock:
            self._heap.clear()
            self._counter = 0
            self._batch_seen = 0
            self.tested = self.accepted = 0
            self._reset_cumul()

    def _reset_cumul(self) -> None:
        self._cum_sum: np.ndarray | None = None   # somme pondérée des lots recalés
        self._cum_weight = 0.0
        self._cum_ref: np.ndarray | None = None   # plan vert du 1er lot (référence)
        self._cum_window: np.ndarray | None = None
        self.cum_frames = 0
        self.cum_batches = 0

    # ── Production du stack ──────────────────────────────────────────────

    def build_stack(self, r_gain: float = 1.0, b_gain: float = 1.0) -> StackResult:
        """Mode élite : empile tout le pool (sans le vider)."""
        t0 = time.perf_counter()
        with self._lock:
            entries = list(self._heap)
        if not entries:
            raise RuntimeError("pool vide — appeler add_frame() avant build_stack()")
        acc, n_aps, quality = self._stack_entries(entries)
        rgb = self._finish(acc, entries[0].rgb_q is not None, r_gain, b_gain)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        log.info("[LuckyStackRaw] %d frames, %d APs, %.0fms", len(entries), n_aps, elapsed_ms)
        return StackResult(rgb=rgb, n_frames=len(entries), n_aps=n_aps,
                           mean_quality=quality, elapsed_ms=elapsed_ms,
                           recenter=self._last_recenter)

    def resize_pool(self, buffer_size: int, keep_percent: float | None = None) -> None:
        """Change la taille du pool en cours de route (élite : N meilleures ;
        cumul : taille du lot et part gardée). Une réduction jette les moins
        bonnes images ; le plafond mémoire du premier ajout reste valable."""
        with self._lock:
            if keep_percent is not None:
                self.keep_percent = float(keep_percent)
            self.batch_size = int(buffer_size)
            n = max(2, round(buffer_size * self.keep_percent / 100.0)) if self.cumulative else int(buffer_size)
            self.requested_buffer = n
            self.memory_capped = self._mem_cap is not None and n > self._mem_cap
            if self.memory_capped:
                n = self._mem_cap
            self.buffer_size = n
            while len(self._heap) > self.buffer_size:
                heapq.heappop(self._heap)

    def batch_ready(self) -> bool:
        """Mode cumul : le lot en cours a vu ses `batch_size` images."""
        with self._lock:
            return self.cumulative and self._batch_seen >= self.batch_size

    def flush_batch(self, min_frames: int = 2, r_gain: float = 1.0,
                    b_gain: float = 1.0) -> StackResult | None:
        """Mode cumul : empile les meilleures images du lot, vide le pool pour
        le lot suivant, recale ce stack sur celui du 1er lot et l'ajoute à la
        somme. Retourne le cumul courant (None si le lot est trop maigre)."""
        t0 = time.perf_counter()
        with self._lock:
            entries = list(self._heap)
            self._heap.clear()
            self._batch_seen = 0
        if len(entries) < min_frames:
            return None
        acc, n_aps, quality = self._stack_entries(entries)
        green = np.ascontiguousarray(acc[:, :, 1], dtype=np.float32)
        if self._cum_ref is None:
            self._cum_ref = green
            self._cum_window = cv2.createHanningWindow(green.shape[::-1], cv2.CV_32F)
        elif self.align_enabled:
            (dx, dy), _resp = cv2.phaseCorrelate(self._cum_ref, green, self._cum_window)
            m = np.float32([[1, 0, -dx], [0, 1, -dy]])
            h, w = green.shape
            acc = cv2.warpAffine(acc, m, (w, h), flags=cv2.INTER_LINEAR,
                                 borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        weight = max(float(np.mean([e.score for e in entries])), 1e-6)
        if self._cum_sum is None:
            self._cum_sum = np.zeros_like(acc)
        self._cum_sum += acc * weight
        self._cum_weight += weight
        self.cum_frames += len(entries)
        self.cum_batches += 1
        rgb = self._finish(self._cum_sum / self._cum_weight, entries[0].rgb_q is not None,
                           r_gain, b_gain)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        log.info("[LuckyStackRaw] lot %d : %d frames, %d APs, %.0fms (cumul %d frames)",
                 self.cum_batches, len(entries), n_aps, elapsed_ms, self.cum_frames)
        return StackResult(rgb=rgb, n_frames=self.cum_frames, n_aps=n_aps,
                           mean_quality=quality, elapsed_ms=elapsed_ms,
                           recenter=self._last_recenter)

    def _reject_false_matches(self, dx: np.ndarray, dy: np.ndarray,
                              quality: np.ndarray) -> np.ndarray:
        """Un AP petit sur des motifs répétés (bandes de Jupiter) peut se
        caler sur le motif voisin avec une bonne corrélation : son vecteur
        s'écarte alors de 10 px et plus du mouvement d'ensemble, quand la
        turbulence ne déplace localement que de 1 à 2 px. Mesuré sur un SER
        Jupiter : ces faux appariements (10 % des AP) écrasaient le disque de
        7 % en largeur via le champ IDW. Ils sont exclus (qualité 0)."""
        if self.max_ap_shift <= 0:
            return quality
        ok = quality > self.min_ap_quality
        if ok.sum() < 3:
            return quality
        mx, my = float(np.median(dx[ok])), float(np.median(dy[ok]))
        bad = np.hypot(dx - mx, dy - my) > self.max_ap_shift
        return np.where(bad, np.float32(0.0), quality).astype(np.float32)

    def _finish(self, acc: np.ndarray, is_rgb: bool, r_gain: float, b_gain: float) -> np.ndarray:
        """Accumulateur normalisé → RGB float32 [0, 65535]."""
        if is_rgb:
            # échelle commune avec le chemin Bayer : [0, 65535] pleine échelle
            rgb = acc * np.float32(65535.0 / self.full_scale)
            rgb[:, :, 0] *= r_gain
            rgb[:, :, 2] *= b_gain
            return rgb
        bayer_stack = merge_rggb(acc[:, :, 0], acc[:, :, 1], acc[:, :, 2], acc[:, :, 3])
        return hb.debayer_f32(np.ascontiguousarray(bayer_stack), r_gain, b_gain)

    def _stack_unaligned(self, entries: list[_PoolEntry]) -> tuple[np.ndarray, int, float]:
        """Alignement coupé : moyenne des images telles quelles, pondérée par
        la netteté. Même accumulateur que _stack_entries."""
        s_max = max(entries[0].score, 1e-10)
        acc, total = None, 0.0
        for e in entries:
            img = (self._unpack(e.rgb_q) if e.rgb_q is not None
                   else np.stack(split_rggb(self._unpack(e.bayer_q)), axis=-1))
            weight = max(float(e.score / s_max), 1e-6)
            if acc is None:
                acc = np.zeros_like(img)
            acc += img * np.float32(weight)
            total += weight
        acc /= total
        return acc, 0, 1.0

    def _frame_offset(self, ref: _PoolEntry, ref_g1: np.ndarray, entry: _PoolEntry,
                      g1: np.ndarray) -> tuple[tuple[int, int], str]:
        """Décalage global prédit de l'image (px demi-résolution, image −
        référence) et méthode : barycentre du disque ou corrélation de phase."""
        if self.target != "surface" and ref.center is not None and entry.center is not None:
            return (int(round(entry.center[0] - ref.center[0])),
                    int(round(entry.center[1] - ref.center[1]))), "disque"
        # Surface (ou pas de disque entier) : corrélation de phase sur tout le
        # plan vert, fenêtrée (Hann) contre les bords. Mesure le décalage de
        # g1 par rapport à ref_g1, même convention que le barycentre. Faite
        # sur le plan réduit de moitié (12 ms au lieu de 51 en 1080p sur le
        # Pi 5) : ±1 px suffit, les AP affinent ensuite dans leur rayon.
        k = 2 if min(ref_g1.shape) >= 256 else 1
        if self._pc_ref_key != ref.counter:   # référence réduite, une fois par stack
            small = ref_g1[::k, ::k] if k == 1 else cv2.resize(ref_g1, None, fx=1 / k, fy=1 / k,
                                                                interpolation=cv2.INTER_AREA)
            self._pc_ref = np.ascontiguousarray(small, dtype=np.float32)
            self._pc_ref_key = ref.counter
            if self._pc_window is None or self._pc_window.shape != self._pc_ref.shape:
                self._pc_window = cv2.createHanningWindow(self._pc_ref.shape[::-1], cv2.CV_32F)
        cur = g1 if k == 1 else cv2.resize(g1, self._pc_ref.shape[::-1], interpolation=cv2.INTER_AREA)
        (dx, dy), _resp = cv2.phaseCorrelate(self._pc_ref, np.ascontiguousarray(cur, dtype=np.float32),
                                             self._pc_window)
        return (int(round(dx * k)), int(round(dy * k))), "surface"

    def _stack_entries(self, entries: list[_PoolEntry]) -> tuple[np.ndarray, int, float]:
        """Aligne (AP multi-points) et empile des images du pool. Retourne
        l'accumulateur normalisé : plans Bayer (h2, w2, 4) R/G1/G2/B, ou RGB
        pleine résolution pour une source déjà débayérisée."""
        entries = list(entries)
        entries.sort(key=lambda e: e.score, reverse=True)
        if not self.align_enabled:
            return self._stack_unaligned(entries)
        ref = entries[0]
        ref_g1 = self._unpack(ref.g1_q)
        h2, w2 = ref_g1.shape

        positions = ap_grid.build_grid(w2, h2, self.patch_size)
        positions = ap_grid.filter_by_quality(positions, ref_g1, self.full_scale,
                                               self.patch_size)
        ap_x = positions[:, 0].astype(np.int32)
        ap_y = positions[:, 1].astype(np.int32)
        n_aps = len(positions)

        field_builder = DisplacementFieldBuilder()
        full_grid = half_grid = None   # grilles du chemin RGB (créées au besoin)

        # Accumulateur unique (h2, w2, 4) : les 4 plans Bayer empilés en
        # canaux → un seul cv2.remap multi-canal par frame au lieu de 4 (même
        # carte de déplacement pour tous), puis une seule accumulation
        # pondérée vectorisée. Mesuré ~2× plus rapide que 4 remaps séparés.
        acc = None
        total_weight = 0.0
        quality_sum = 0.0
        quality_count = 0
        scores = np.array([e.score for e in entries], dtype=np.float32)
        s_max = float(scores.max()) if scores.max() > 1e-10 else 1.0
        methods: set[str] = set()

        for entry, raw_score in zip(entries, scores):
            if entry is ref:
                dx = np.zeros(n_aps, dtype=np.float32)
                dy = np.zeros(n_aps, dtype=np.float32)
                quality = np.ones(n_aps, dtype=np.float32)
            else:
                # Recentrage : la dérive du suivi est prédite (barycentre du
                # disque ou corrélation de phase), les AP ne cherchent que la
                # turbulence autour (sinon une dérive > rayon était perdue).
                g1 = self._unpack(entry.g1_q)
                offset, how = self._frame_offset(ref, ref_g1, entry, g1)
                methods.add(how)
                dx, dy, quality = self._align(ref_g1, g1, ap_x, ap_y,
                                               self.patch_size, self.search_radius, offset)
                quality = self._reject_false_matches(dx, dy, quality)

            field_builder.precompute(h2, w2, positions, quality, self.min_ap_quality)
            map_x, map_y = field_builder.build_remap(h2, w2, positions, dx, dy, quality,
                                                       self.min_ap_quality)

            if entry.rgb_q is not None:
                rgb_e = self._unpack(entry.rgb_q)
                # Source RGB : champ de déplacement (demi-résolution) agrandi
                # ×2 en pleine résolution, warp des 3 canaux.
                H, W = rgb_e.shape[:2]
                if full_grid is None:
                    full_grid = np.meshgrid(np.arange(W, dtype=np.float32), np.arange(H, dtype=np.float32))
                    half_grid = np.meshgrid(np.arange(w2, dtype=np.float32), np.arange(h2, dtype=np.float32))
                fx = full_grid[0] + 2.0 * cv2.resize(map_x - half_grid[0], (W, H), interpolation=cv2.INTER_LINEAR)
                fy = full_grid[1] + 2.0 * cv2.resize(map_y - half_grid[1], (W, H), interpolation=cv2.INTER_LINEAR)
                warped = cv2.remap(rgb_e, fx, fy, cv2.INTER_LINEAR,
                                   borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            else:
                r, g1, g2, b = split_rggb(self._unpack(entry.bayer_q))
                planes = np.stack([r, g1, g2, b], axis=-1)  # (h2, w2, 4) float32
                warped = cv2.remap(planes, map_x, map_y, cv2.INTER_LINEAR,
                                   borderMode=cv2.BORDER_CONSTANT, borderValue=0)

            weight = float(raw_score / s_max) * (0.5 + 0.5 * float(np.mean(quality)))
            weight = max(weight, 1e-6)
            if acc is None:
                acc = np.zeros_like(warped)
            acc += warped * weight
            total_weight += weight
            quality_sum += float(np.mean(quality))
            quality_count += 1

        acc /= total_weight
        self._last_recenter = "mixte" if len(methods) > 1 else next(iter(methods), "")
        return acc, n_aps, quality_sum / max(quality_count, 1)

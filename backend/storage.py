"""Organisation du stockage local — un seul endroit qui décide OÙ et SOUS
QUEL NOM chaque fichier est écrit, et qui sait les ré-énumérer pour l'UI.

Pourquoi centraliser : Rpicamera2 éparpillait les chemins (~/images daté,
~/Videos, ~/stacks/{lucky,live} datés) et Multicam utilisait des dossiers
plats (/photos, /timelapse). Pour que la galerie web puisse tout parcourir
sans connaître les conventions de chaque mode, tout passe par ici.

Arborescence (base configurable, défaut ~/rpicamera3, sur NVMe) :

    <base>/
      photos/<YYYY-MM-DD>/     photo_<stamp>.{jpg,png,fits}
      videos/<YYYY-MM-DD>/     video_<stamp>.{ser,mp4}
      stacks/lucky/<date>/     lucky_<stamp>.{png,fits}
      stacks/live/<date>/      live_<stamp>.{png,fits}
      stacks/galaxy/<date>/    galaxy_<stamp>.png  (filtre structure appliqué)
      timelapse/<session_id>/  (dossier de session, voir timelapse.py)
      allsky/<session_id>/
      poses/<objet>_<date>/    poses brutes FITS d'un empilement caméra
                               Live/Galaxy (voir capture/raw_poses.py)

Sous-dossiers datés pour photos/vidéos/stacks (une nuit = un dossier) ;
dossiers par session pour timelapse/allsky.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

DEFAULT_BASE = Path.home() / "rpicamera3"

# Catégories énumérables par l'UI → (sous-chemin, extensions reconnues)
_CATEGORIES = {
    "photos": ("photos", {".jpg", ".jpeg", ".png", ".fits"}),
    "videos": ("videos", {".ser", ".h264", ".mjpeg", ".mp4"}),
    "lucky": ("stacks/lucky", {".png", ".fits"}),
    "live": ("stacks/live", {".png", ".fits"}),
    "galaxy": ("stacks/galaxy", {".png", ".fits"}),
    "jsk": ("stacks/jsk", {".png", ".fits"}),
    "poses": ("poses", {".fits"}),   # listées par séquence (list_pose_sessions)
}


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]


class Storage:
    def __init__(self, base: str | Path = DEFAULT_BASE) -> None:
        self.base = Path(base)

    def _dated(self, sub: str) -> Path:
        d = self.base / sub / date.today().isoformat()
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ── Chemins d'écriture ───────────────────────────────────────────────
    def photo_path(self, ext: str) -> Path:
        return self._dated("photos") / f"photo_{_stamp()}.{ext.lstrip('.')}"

    def video_path(self, ext: str) -> Path:
        return self._dated("videos") / f"video_{_stamp()}.{ext.lstrip('.')}"

    def stack_path(self, mode: str, ext: str) -> Path:
        """mode ∈ {lucky, live} (ou autre nom de mode produisant un stack)."""
        return self._dated(f"stacks/{mode}") / f"{mode}_{_stamp()}.{ext.lstrip('.')}"

    def timelapse_dir(self) -> Path:
        d = self.base / "timelapse"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def allsky_dir(self) -> Path:
        d = self.base / "allsky"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ── Énumération pour l'UI ────────────────────────────────────────────
    def list_items(self, category: str, limit: int = 200) -> list[dict]:
        """Fichiers d'une catégorie (photos/videos/lucky/live), plus récents
        d'abord, avec métadonnées pour la galerie."""
        if category not in _CATEGORIES:
            raise ValueError(f"catégorie inconnue: {category!r} (attendu: {list(_CATEGORIES)})")
        sub, exts = _CATEGORIES[category]
        root = self.base / sub
        if not root.exists():
            return []
        files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in exts]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        out = []
        for p in files[:limit]:
            st = p.stat()
            out.append({
                "name": p.name,
                "rel": str(p.relative_to(self.base)),
                "type": p.suffix.lstrip(".").lower(),
                "size_mb": round(st.st_size / 1_000_000, 2),
                "mtime": st.st_mtime,
            })
        return out

    def list_sessions(self, kind: str, limit: int = 100) -> list[dict]:
        """Sessions timelapse ou allsky (kind ∈ {timelapse, allsky})."""
        root = self.base / kind
        if not root.exists():
            return []
        dirs = [d for d in root.iterdir() if d.is_dir()]
        dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        out = []
        for d in dirs[:limit]:
            frames = sum(1 for _ in d.glob("*.jpg")) + sum(1 for _ in d.glob("*.fits"))
            out.append({
                "session_id": d.name,
                "rel": str(d.relative_to(self.base)),
                "frames": frames,
                "mtime": d.stat().st_mtime,
            })
        return out

    def list_pose_sessions(self, limit: int = 200) -> list[dict]:
        """Séquences de poses brutes (dossiers de poses/), plus récentes d'abord."""
        root = self.base / "poses"
        if not root.exists():
            return []
        dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
        out = []
        for d in dirs[:limit]:
            files = [f for f in d.iterdir() if f.is_file() and f.suffix.lower() == ".fits"]
            out.append({
                "name": d.name,
                "rel": str(d.relative_to(self.base)),
                "frames": len(files),
                "size_mb": round(sum(f.stat().st_size for f in files) / 1_000_000, 1),
                "mtime": d.stat().st_mtime,
            })
        return out

    def pose_session_dir(self, rel: str) -> Path | None:
        """Dossier d'une séquence de poses/ (un seul niveau sous poses/), ou None."""
        p = self.resolve(rel)
        if p is None or not p.is_dir() or p.parent != (self.base / "poses").resolve():
            return None
        return p

    def is_gallery_file(self, path: Path) -> bool:
        """Vrai si `path` est un fichier qu'une catégorie de la galerie
        énumère (seuls ceux-là sont supprimables depuis l'UI)."""
        base = self.base.resolve()
        for sub, exts in _CATEGORIES.values():
            try:
                path.resolve().relative_to(base / sub)
            except ValueError:
                continue
            if path.suffix.lower() in exts:
                return True
        return False

    def resolve(self, rel: str) -> Path | None:
        """Chemin absolu d'un `rel` renvoyé par list_* — refuse toute
        échappée hors de la base (sécurité : l'UI envoie des chemins)."""
        p = (self.base / rel).resolve()
        try:
            p.relative_to(self.base.resolve())
        except ValueError:
            return None
        return p if p.exists() else None

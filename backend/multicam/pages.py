"""Sert les pages Multicam (web/multicam/, copie non modifiée) sous /mc/.

Les pages référencent leurs fichiers en absolu (/static/ui.css,
importScripts('/static/opencv-bindings.min.js')…), or /static est celui de
Rpicamera3 : on réécrit /static/ → /mc/ à la volée dans le HTML, le JS et le
CSS servis, les fichiers sur disque restent ceux de Multicam (synchronisés
par tools/sync_multicam_web.sh). Les liens de navigation vers Guidage et
Galerie de Multicam sont masqués : leurs routes serveur n'existent pas ici
(guidage = M8S, galerie = onglet Rpicamera3) ; « Caméra » (/) ramène à
l'interface Rpicamera3.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, RedirectResponse, Response

router = APIRouter()

MC_DIR = Path(__file__).resolve().parent.parent.parent / "web" / "multicam"
_TEXT_EXTS = {".html", ".js", ".css"}
_HIDE_NAV = ('<style>/* Rpicamera3 : pages Multicam sans routes ici */'
             'a[href$="guidage.html"],a[href$="photos_gallery.html"]{display:none!important}</style>')
# Le lien « Caméra » et le logo ramènent au choix du mode de traitement
# (Pi 5 ou navigateur) au lieu d'ouvrir directement l'interface Rpicamera3 ;
# curseur « Meilleures … % » de Lucky étendu à 100 %.
_MODE_LINK = (
    '<script>addEventListener("DOMContentLoaded",()=>{'
    'document.querySelectorAll(\'a[href="/"]\').forEach(a=>{a.href="/?choose";'
    'if(!a.classList.contains("brand")){a.textContent="⇄ Mode";'
    'a.title="Changer de mode de traitement (Pi 5 ou navigateur)";}});'
    # Sélection locale jusqu'à 100 % (stacker.js le gère : seuil au minimum
    # de la fenêtre) : la présélection du Pi peut faire tout le tri, et le
    # GPU suit sans peine si on empile tout ce qui arrive.
    'const q=document.getElementById("quality-slider");if(q)q.max="100";'
    '});</script>')
# Badge « calcul GPU / processeur », en tête de la zone d'image (au-dessus
# du bandeau de Multicam) : Multicam ne signale que l'échec du WebGPU
# (#gpu-warn) ; le badge dit aussi quand le GPU est actif, et suit ce
# bandeau, qui reflète la décision réelle de la page.
_GPU_BADGE = (
    # le badge remplace le bandeau de Multicam, qui couvrait l'image sur
    # téléphone (raison au toucher du badge) ; statistiques plus lisibles
    '<style>#gpu-warn{display:none!important}'
    '@media (max-width:760px){.stats{font-size:13px!important}}</style>'
    '<script src="/static/gpu_check.js"></script><script>'
    'addEventListener("DOMContentLoaded",async()=>{'
    'const b=document.createElement("div"),zone=document.querySelector(".view-banner");'
    'b.style.cssText="display:inline-block;margin-bottom:6px;padding:4px 10px;border-radius:12px;'
    'font:12px system-ui,sans-serif;color:#000;opacity:.85;cursor:help;'
    '"+(zone?"":"position:fixed;left:8px;top:8px;z-index:9999");'
    'zone?zone.prepend(b):document.body.appendChild(b);'
    'const r=await rc3GpuCheck();'
    'const show=(gpu,why)=>{b.textContent=gpu?"⚡ Calcul GPU (WebGPU)":"🐢 Calcul processeur";'
    'b.style.background=gpu?"#7c7":"#fa4";b.title=why;b.onclick=()=>alert(why);};'
    'show(r.gpu,r.why);'
    'const w=document.getElementById("gpu-warn");'
    'if(w)new MutationObserver(()=>{if(!w.classList.contains("hidden"))show(false,'
    'r.gpu?(document.getElementById("gpu-reason")||{}).textContent||"WebGPU refusé par la page":r.why);})'
    '.observe(w,{attributes:true,attributeFilter:["class"]});});</script>')


@router.get("/mc")
@router.get("/mc/")
async def mc_index() -> RedirectResponse:
    return RedirectResponse("/mc/live_stack.html")


@router.get("/mc/{path:path}")
async def mc_file(path: str) -> Response:
    target = (MC_DIR / path).resolve()
    try:
        target.relative_to(MC_DIR)
    except ValueError:
        return Response(status_code=404)
    if not target.is_file():
        return Response(status_code=404)
    if target.suffix not in _TEXT_EXTS:
        return FileResponse(target)
    text = target.read_text(encoding="utf-8").replace("/static/", "/mc/")
    if target.suffix == ".html":
        text = text.replace("</head>", _HIDE_NAV + _MODE_LINK + _GPU_BADGE + "</head>", 1)
    media = mimetypes.guess_type(target.name)[0] or "text/plain"
    if target.suffix == ".js":
        media = "text/javascript"
    return Response(text, media_type=media + "; charset=utf-8",
                    headers={"Cache-Control": "no-store"})

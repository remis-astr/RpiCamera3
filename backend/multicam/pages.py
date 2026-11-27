"""Sert les pages Multicam (web/multicam/, copie non modifiée) sous /mc/.

Les pages référencent leurs fichiers en absolu (/static/ui.css,
importScripts('/static/opencv-bindings.min.js')…), or /static est celui de
Rpicamera3 : on réécrit /static/ → /mc/ à la volée dans le HTML, le JS et le
CSS servis, les fichiers sur disque restent ceux de Multicam (synchronisés
par tools/sync_multicam_web.sh). Le lien Galerie de Multicam est masqué
(galerie = onglet Rpicamera3) ; « Caméra » (/) ramène à l'interface
Rpicamera3. Guidage (monture M8S, catalogue GoTo, suivi) parle au M8S par
le relais /m8s/ (backend/api/routes_m8s.py) au lieu du port 8080 de la carte.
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
             'a[href$="photos_gallery.html"]{display:none!important}</style>')
# Guidage : API du M8S par le relais du serveur (même origine) ; la page
# règle aussi la caméra guide de la carte (source, mode, pose, gain, flux de
# mise au point) : ici la caméra est la principale, réglée par Rpicamera3, et
# la caméra guide du M8S se règle sur la carte qui la porte → masqué, seule la
# focale (réglage du M8S pour le plate solve) reste.
_GUIDE_API = ("`${location.protocol}//${location.hostname}:8080`", "`${location.origin}/m8s`")
_GUIDE_HIDE = ('<style>/* Rpicamera3 : caméra guide réglée sur sa propre carte */'
               '#sec-cam .field:not(:has(#cam-focal)),#sec-cam .note,#view-focus{display:none!important}'
               '</style>')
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

# Gain effectif, plafond des champs et pastille LCG/HCG : gain_badge.js des
# pages Multicam, alimenté par /api/gain_info (backend/multicam/control.py).
# Interrupteur ClearHDR du Pi près du gain (mode distant) : la caméra est
# rouverte côté Pi, puis la page se recharge (bornes de gain, flux 16 bits).
_HDR_TOGGLE = (
    # pastille LCG/HCG de gain_badge.js : à sa taille, sous le champ (la
    # ligne est une grille libellé | champ, elle s'y étirait)
    '<style>.field>span[title^="Gain de conversion"]{grid-column:2;justify-self:start}</style>'
    '<script>addEventListener("DOMContentLoaded",async()=>{'
    'const s=await fetch("/api/control/status").then(r=>r.json()).catch(()=>null);'
    'const e=document.getElementById("gain-input")||document.getElementById("cam-gain");'
    'if(!s||!s.hdr_available||!e)return;'
    'const l=document.createElement("label");l.style.cssText="display:flex;gap:6px;align-items:center;font-size:12px;margin-top:4px;grid-column:1/-1";'
    'l.title="ClearHDR du capteur : ~14,6 IL au lieu de 12,4 à gain 1, cadence ÷2, gain ≤ ×15,8, plein champ seulement";'
    'const c=document.createElement("input");c.type="checkbox";c.checked=s.hdr;'
    'l.append(c,document.createTextNode("HDR capteur (ClearHDR)"));e.insertAdjacentElement("afterend",l);'
    'c.onchange=async()=>{c.disabled=true;const r=await fetch("/api/control/hdr",{method:"POST",'
    'headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:c.checked})}).then(r=>r.json()).catch(e=>({error:String(e)}));'
    'if(r.error){alert(r.error);c.checked=!c.checked;c.disabled=false;}else location.reload();};});</script>')

# Zone capteur (fenêtre libre IMX585) tracée sur l'aperçu du Pi, sous le menu
# ROI (recadrage logiciel) de Lucky/Live : voir web/static/mc_sensor_zone.js.
_SENSOR_ZONE = '<script src="/static/mc_sensor_zone.js"></script>'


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
    if target.name == "guidage.html":
        # page sans calcul ni caméra : ni badge GPU, ni ClearHDR, ni zone capteur
        assert _GUIDE_API[0] in text, "guidage.html : base de l'API M8S introuvable"
        text = text.replace(*_GUIDE_API).replace("</head>", _HIDE_NAV + _MODE_LINK + _GUIDE_HIDE + "</head>", 1)
    elif target.suffix == ".html":
        text = text.replace("</head>", _HIDE_NAV + _MODE_LINK + _GPU_BADGE + _HDR_TOGGLE + _SENSOR_ZONE + "</head>", 1)
    elif target.name == "goto_catalog.js":
        # chemins absolus : le module sert aussi la vue Guidage de l'UI (page « / »)
        assert "'catalog/" in text, "goto_catalog.js : chemins du catalogue introuvables"
        text = text.replace("'catalog/", "'/mc/catalog/")
    media = mimetypes.guess_type(target.name)[0] or "text/plain"
    if target.suffix == ".js":
        media = "text/javascript"
    return Response(text, media_type=media + "; charset=utf-8",
                    headers={"Cache-Control": "no-store"})

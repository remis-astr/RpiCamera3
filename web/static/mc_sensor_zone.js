// Zone capteur depuis les pages Multicam (mode distant) : le menu « ROI » de
// Multicam n'est qu'un recadrage logiciel centré, le capteur lit toujours tout
// le mode. Ici, la zone tracée sur l'aperçu du Pi devient la fenêtre lue par
// l'IMX585 (mode roi du driver), d'où la cadence. Même conversion écran →
// pixels natifs que l'onglet Capture (app.js). Le canevas de Multicam montre
// l'empilement, pas l'image capteur : on trace sur l'image capteur actuelle
// (/api/mc/snapshot.jpg, rafraîchie), dans une fenêtre à part. Injecté par
// backend/multicam/pages.py, fichiers Multicam intacts.
(() => {
  const post = (path, body) => fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }).then((r) => r.json()).catch((e) => ({ error: String(e) }));

  // Cadence estimée d'une fenêtre, taille alignée comme le fera le driver
  function roiPreview(st, w, h) {
    const [mw, mh] = st.roi_min, [sw, sh] = st.roi_step, [fw, fh] = st.sensor_size;
    const al = (v, lo, s, hi) => Math.min(lo + Math.round((Math.max(lo, Math.min(hi, v)) - lo) / s) * s, hi - (hi - lo) % s);
    const rw = al(w, mw, sw, fw), rh = al(h, mh, sh, fh), t = st.crop_timing;
    let fps = null;
    if (t) {
      const hmax = st.crop_fast ? Math.max(t.hmax_floor, Math.ceil(t.hmax * rw / t.full_width)) : t.hmax;
      fps = t.clock_hz / (hmax * (rh + t.vblank_lines));
    }
    return { w: rw, h: rh, fps };
  }
  const fpsText = (f) => (f ? ` · ≤ ${Math.round(f)} i/s` : "");

  // Rectangle où l'image est dessinée dans l'<img> (object-fit: contain)
  function imageBox(img, wrap) {
    const r = img.getBoundingClientRect(), w = wrap.getBoundingClientRect();
    const nw = img.naturalWidth, nh = img.naturalHeight;
    if (!nw || !nh) return null;
    const k = Math.min(r.width / nw, r.height / nh);
    return { x: r.left - w.left + (r.width - nw * k) / 2, y: r.top - w.top + (r.height - nh * k) / 2, k, nw, nh };
  }

  function openDialog(st) {
    const cur = st.raw_modes_info.find((m) => m.name === st.raw_mode) || {};
    const ov = document.createElement("div");
    ov.style.cssText = "position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,.85);display:flex;"
      + "flex-direction:column;align-items:center;justify-content:center;gap:8px;padding:12px;font:14px system-ui,sans-serif;color:#ddd";
    ov.innerHTML = `
      <div style="max-width:900px;text-align:center">Tracer la zone sur l'aperçu : le capteur ne lira plus
        qu'elle. Un simple clic recentre la fenêtre actuelle.</div>
      <div class="rc3-wrap" style="position:relative;touch-action:none;cursor:crosshair;max-width:min(900px,100%)">
        <img style="display:block;max-width:100%;max-height:65vh;min-width:200px;min-height:120px">
        <div class="rc3-rect" style="position:absolute;display:none;border:2px solid #fc3;pointer-events:none"></div>
      </div>
      <div class="rc3-info" style="min-height:1.2em"></div>
      <div style="display:flex;gap:8px">
        <button type="button" class="rc3-full">Plein champ (binning)</button>
        <button type="button" class="rc3-close">Fermer</button>
      </div>`;
    document.body.appendChild(ov);
    const $ = (s) => ov.querySelector(s);
    const wrap = $(".rc3-wrap"), img = $("img"), rect = $(".rc3-rect"), info = $(".rc3-info");
    // Image ACTUELLE du capteur, rafraîchie en continu : /preview.mjpeg est
    // figé tant que la page lit le flux /ws/raw (la planète a pu bouger).
    let open = true;
    const refresh = () => { if (open) img.src = "/api/mc/snapshot.jpg?t=" + Date.now(); };
    img.onload = () => setTimeout(refresh, 250);
    img.onerror = () => setTimeout(refresh, 1000);
    refresh();
    const close = () => { open = false; img.src = ""; ov.remove(); };
    $(".rc3-close").onclick = close;
    info.textContent = cur.sensor_crop
      ? `Zone actuelle ${cur.width}×${cur.height}${fpsText(cur.fps_max)}` : `Plein champ ${cur.width}×${cur.height}`;
    if (st.hdr) {
      info.textContent = "ClearHDR actif : modes plein champ seulement (couper le HDR pour tracer une zone)";
      wrap.style.pointerEvents = "none";
    }
    const apply = async (path, body) => {
      open = false;
      info.textContent = "Réouverture de la caméra…";
      const r = await post(path, body);
      if (r.error) { info.textContent = "⚠ " + r.error; open = true; refresh(); return; }
      location.reload();   // bornes, mode et dimensions de la page à jour
    };
    $(".rc3-full").onclick = () => apply("/api/control/mode", { name: st.raw_modes_info[0].name });

    let start = null;
    const local = (e) => { const w = wrap.getBoundingClientRect(); return { x: e.clientX - w.left, y: e.clientY - w.top }; };
    const toNative = (k, box) => (cur.sensor_crop ? 1 : st.sensor_size[0] / box.nw) / box.k * k;
    wrap.addEventListener("pointerdown", (e) => { e.preventDefault(); wrap.setPointerCapture(e.pointerId); start = local(e); });
    wrap.addEventListener("pointermove", (e) => {
      if (!start) return;
      const p = local(e), box = imageBox(img, wrap);
      Object.assign(rect.style, { display: "block", left: Math.min(p.x, start.x) + "px", top: Math.min(p.y, start.y) + "px",
        width: Math.abs(p.x - start.x) + "px", height: Math.abs(p.y - start.y) + "px" });
      if (box) {
        const r = roiPreview(st, toNative(Math.abs(p.x - start.x), box), toNative(Math.abs(p.y - start.y), box));
        info.textContent = `Zone ${r.w}×${r.h}${fpsText(r.fps)}`;
      }
    });
    wrap.addEventListener("pointerup", (e) => {
      if (!start) return;
      const a = start, b = local(e), box = imageBox(img, wrap);
      start = null;
      rect.style.display = "none";
      if (!box) return;
      // écran → pixels de l'image affichée → pixels natifs depuis le centre
      const [sw, sh] = st.sensor_size, [ox, oy] = st.crop_offset;
      const scale = cur.sensor_crop ? 1 : sw / box.nw;
      const ia = { x: (a.x - box.x) / box.k, y: (a.y - box.y) / box.k };
      const ib = { x: (b.x - box.x) / box.k, y: (b.y - box.y) / box.k };
      const cx = (ia.x + ib.x) / 2, cy = (ia.y + ib.y) / 2;
      const off = cur.sensor_crop
        ? { x: Math.round(ox + cx - box.nw / 2), y: Math.round(oy + cy - box.nh / 2) }
        : { x: Math.round(cx * scale - sw / 2), y: Math.round(cy * scale - sh / 2) };
      if (Math.abs(b.x - a.x) < 8 && Math.abs(b.y - a.y) < 8) {
        if (!cur.sensor_crop) { info.textContent = "Tracer un rectangle pour choisir la zone"; return; }
        apply("/api/control/crop", { x: off.x, y: off.y, mode: cur.name });   // recentre la fenêtre actuelle
        return;
      }
      apply("/api/control/roi", { x: off.x, y: off.y,
        width: Math.round(Math.abs(ib.x - ia.x) * scale), height: Math.round(Math.abs(ib.y - ia.y) * scale) });
    });
  }

  // Suivi de la planète par la fenêtre capteur (page Lucky seulement) : le Pi
  // déplace la fenêtre en plein flux quand le disque s'écarte du centre
  // (backend/multicam/raw_stream.py). La page Live Stack le coupe.
  async function trackField(after) {
    const lucky = /lucky/.test(location.pathname);
    let want = false;
    try { want = lucky && localStorage.getItem("rc3.mc.track") === "1"; } catch (e) {}
    const cur = await fetch("/api/mc/track").then((r) => r.json()).catch(() => null);
    if (cur && cur.enabled !== want) post("/api/mc/track", { enabled: want });
    if (!lucky) return;
    const f = document.createElement("div");
    f.className = "field";
    f.innerHTML = `<label title="Planète entière, zone capteur choisie (crop) : quand le disque s'écarte du centre, le Pi déplace la fenêtre lue par le capteur pour le rattraper, sans couper le flux. Les images prises pendant un déplacement ne sont pas envoyées. Choisir la cible Planète. Activable pendant la capture.">Suivi</label>
      <label style="display:flex;gap:6px;align-items:center;font-size:12px"><input type="checkbox"> Suivre la planète</label>
      <div class="rc3-track" style="grid-column:1/-1;font-size:11px;opacity:.8"></div>`;
    after.insertAdjacentElement("afterend", f);
    const box = f.querySelector("input"), out = f.querySelector(".rc3-track");
    box.checked = want;
    box.onchange = () => {
      try { localStorage.setItem("rc3.mc.track", box.checked ? "1" : "0"); } catch (e) {}
      post("/api/mc/track", { enabled: box.checked }).then(show);
    };
    function show(s) {
      if (!s || s.error) return;
      out.textContent = s.enabled
        ? `${s.state} · ${s.moves} déplacement(s), ${s.skipped} image(s) écartée(s) · fenêtre ${s.offset[0]}/${s.offset[1]}` : "";
    }
    setInterval(() => { if (box.checked) fetch("/api/mc/track").then((r) => r.json()).then(show).catch(() => {}); }, 2000);
  }

  addEventListener("DOMContentLoaded", async () => {
    const st = await fetch("/api/control/status").then((r) => r.json()).catch(() => null);
    if (!st || !st.roi_available) return;
    // sous le menu « ROI » (recadrage logiciel) de Lucky / Live
    const anchor = document.getElementById("roi-select")?.closest(".field");
    if (!anchor) return;
    const f = document.createElement("div");
    f.className = "field";
    const cur = st.raw_modes_info.find((m) => m.name === st.raw_mode) || {};
    f.innerHTML = `<label title="Fenêtre lue par le capteur : seule cette zone est lue, d'où une cadence plus haute (le menu ROI ne fait que recadrer après lecture)">Zone capteur</label>
      <button type="button">✛ ${cur.sensor_crop ? `${cur.width}×${cur.height}${fpsText(cur.fps_max)}` : "Tracer…"}</button>`;
    anchor.insertAdjacentElement("afterend", f);
    trackField(f);
    f.querySelector("button").onclick = async () => {
      // pendant la capture, l'aperçu du Pi est en pause (image figée) et la
      // réouverture couperait le flux : arrêter d'abord
      const stop = document.getElementById("btn-stop");
      if (stop && !stop.classList.contains("hidden")) {
        alert("Arrêter la capture (Stop) avant de choisir la zone capteur.");
        return;
      }
      const fresh = await fetch("/api/control/status").then((r) => r.json()).catch(() => st);
      openDialog(fresh);
    };
  });
})();

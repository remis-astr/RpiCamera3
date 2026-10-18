"use strict";
/*
 * Le navigateur calculera-t-il sur GPU (WebGPU) ou sur le processeur ?
 * Partagé par l'interface Rpicamera3 (bouton « Navigateur ») et le badge
 * injecté dans les pages Multicam (backend/multicam/pages.py).
 *
 * WebGPU n'existe que sur une page sûre (HTTPS, ou origine HTTP déclarée
 * sûre dans chrome://flags), et seulement si le navigateur trouve un GPU.
 */
async function rc3GpuCheck() {
  const origin = location.origin;
  if (!window.isSecureContext) {
    return { gpu: false, why: `page en HTTP : dans Chrome, chrome://flags/#unsafely-treat-insecure-origin-as-secure → ajouter ${origin}, activer, relancer Chrome (ou passer en HTTPS)` };
  }
  if (!navigator.gpu) return { gpu: false, why: "ce navigateur n'a pas WebGPU (Chrome/Edge récents, Safari 26+)" };
  try {
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) return { gpu: false, why: "WebGPU présent mais aucun GPU utilisable (pilote, liste noire)" };
    const info = adapter.info || {};
    return { gpu: true, why: [info.vendor, info.architecture, info.description].filter(Boolean).join(" ") || "GPU" };
  } catch (e) {
    return { gpu: false, why: "erreur WebGPU : " + e.message };
  }
}

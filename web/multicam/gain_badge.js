// Pastille LCG/HCG à côté des champs gain (IMX327/IMX462, driver imx290.c,
// comme le driver imx327_mipi de l'A7S). Le gain saisi reste le gain
// effectif (équivalent LCG) ; à partir du seuil (×3) le driver passe seul en
// gain de conversion haut (HCG : sensibilité ×2,53, bruit de lecture plus
// faible) avec un gain analogique réduit d'autant. La pastille suit la valeur
// du champ (même règle que le driver), y compris quand la page la met à
// jour. Plafond des champs et des indications « 1 – 64 » corrigé au gain
// analogique effectif du capteur (pas de gain numérique). Pas de pastille si
// le capteur n'a pas de bascule (/api/gain_info renvoie hcg: null).
(() => {
  const IDS = ['gain-input', 'cam-gain', 'seq-gain'];
  // plafond seulement : gain max du gain automatique des timelapses
  const LIMIT_ONLY = ['tl-ag-max'];

  function limit(input, max) {
    input.max = max;
    const hint = document.querySelector(`label[for="${input.id}"] .hint`);
    if (hint) hint.textContent = hint.textContent.replace(/\d+(\.\d+)?(?=\)?\s*$)/, max);
    if (parseFloat(input.value) > max) input.value = max;
  }

  function badge(input, hcg) {
    const b = document.createElement('span');
    b.style.cssText = 'display:inline-block;margin-left:6px;padding:1px 6px;border-radius:8px;'
      + 'font-size:0.75em;font-weight:600;vertical-align:middle;cursor:help;';
    b.title = `Gain de conversion : LCG en dessous de ×${hcg.threshold}, HCG au-dessus `
      + '(choisi par le driver ; même gain effectif, bruit de lecture plus faible en HCG)';
    input.insertAdjacentElement('afterend', b);
    let last = null;
    const update = () => {
      const v = parseFloat(input.value);
      const on = Number.isFinite(v) ? v >= hcg.threshold : hcg.active;
      if (on === last) return;
      last = on;
      b.textContent = on ? 'HCG' : 'LCG';
      b.style.background = on ? '#2e7d32' : '#555';
      b.style.color = '#fff';
    };
    input.addEventListener('input', update);
    input.addEventListener('change', update);
    setInterval(update, 500);   // valeurs posées par la page sans événement
    update();
  }

  fetch('/api/gain_info').then((r) => r.json()).then((info) => {
    if (info.gain_max) {
      LIMIT_ONLY.forEach((id) => {
        const input = document.getElementById(id);
        if (input) limit(input, info.gain_max);
      });
    }
    IDS.forEach((id) => {
      const input = document.getElementById(id);
      if (!input) return;
      if (info.gain_max) limit(input, info.gain_max);
      if (info.hcg) badge(input, info.hcg);
    });
  }).catch(() => {});
})();

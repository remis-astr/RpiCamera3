// Processus Node : pipeline ciel profond de Multicam (web/multicam/dso_stacker.js),
// exécuté tel quel sur le Pi 5 (chemin CPU) pour le mode « traitement Pi 5 ».
// Même code que les pages Multicam dans le navigateur → même résultat dans les
// deux modes distants.
//
// Protocole (stdin/stdout, binaire) : chaque message = [uint32 BE longueur JSON]
// [JSON][charge utile de meta.bytes octets].
//   → {cmd:"init", width, height, bayer, opts}                  ← {ok, backend}
//   → {cmd:"frame", black, bytes} + uint16 LE (w×h)             ← {ok, report}
//   → {cmd:"snapshot"}                                           ← {ok, width, height, count, bytes} + float32 RGBA
//   → {cmd:"reset"}                                              ← {ok}
// Les journaux de dso_stacker.js (console.log) partent sur stderr.
import { DsoStacker } from '../../../web/multicam/dso_stacker.js';

console.log = (...a) => console.error(...a);
console.info = console.log;

let stacker = null;
let pending = Buffer.alloc(0);
let busy = Promise.resolve();

function send(meta, payload = null) {
    const m = { ...meta, bytes: payload ? payload.byteLength : 0 };
    const j = Buffer.from(JSON.stringify(m));
    const head = Buffer.alloc(4);
    head.writeUInt32BE(j.length);
    process.stdout.write(Buffer.concat(payload ? [head, j, Buffer.from(payload.buffer, payload.byteOffset, payload.byteLength)]
                                               : [head, j]));
}

async function handle(meta, payload) {
    try {
        if (meta.cmd === 'init') {
            stacker = await DsoStacker.create({ width: meta.width, height: meta.height, bayer: meta.bayer,
                                                forceCpu: true, ...(meta.opts || {}) });
            send({ ok: true, backend: stacker.backend });
        } else if (meta.cmd === 'frame') {
            const data = new Uint16Array(payload.buffer.slice(payload.byteOffset, payload.byteOffset + payload.byteLength));
            const report = await stacker.addFrame(data, { black: meta.black || 0 });
            send({ ok: true, report });
        } else if (meta.cmd === 'snapshot') {
            const s = await stacker.snapshot();
            send({ ok: true, width: s.width, height: s.height, count: s.count }, s.data);
        } else if (meta.cmd === 'reset') {
            await stacker.reset();
            send({ ok: true });
        } else {
            send({ ok: false, error: `commande inconnue : ${meta.cmd}` });
        }
    } catch (e) {
        send({ ok: false, error: String(e && e.stack || e) });
    }
}

process.stdin.on('data', (chunk) => {
    pending = Buffer.concat([pending, chunk]);
    for (;;) {
        if (pending.length < 4) return;
        const jl = pending.readUInt32BE(0);
        if (pending.length < 4 + jl) return;
        const meta = JSON.parse(pending.subarray(4, 4 + jl).toString());
        const need = 4 + jl + (meta.bytes || 0);
        if (pending.length < need) return;
        const payload = pending.subarray(4 + jl, need);
        pending = pending.subarray(need);
        const p = Buffer.from(payload);   // copie : `pending` sera réutilisé
        busy = busy.then(() => handle(meta, p));   // une commande à la fois, dans l'ordre
    }
});
process.stdin.on('end', () => busy.then(() => process.exit(0)));

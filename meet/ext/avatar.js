// Corre en la página de Meet (mundo MAIN), antes que bot.js. La cámara de Nova: un robot 2D dibujado en un canvas
// que se entrega a Meet como pista de vídeo. Solo se toca el VÍDEO: el audio sigue yendo al getUserMedia nativo
// (micrófono «microfono» de PulseAudio); sustituir el audio y engancharse a RTCPeerConnection dejaba Meet mudo
// (09-11), y aquí no se hace ninguna de las dos cosas. La boca sigue el nivel de lo que suena por el micro, que
// meet/puente.py manda por el ws y bot.js reenvía como evento `nova-nivel`. Fotogramas: meet/avatar/, servidos
// por el puente (http://127.0.0.1:8772/avatar/, con CORS para que el canvas no quede «tainted»).
// Con la cara realista (INFRA-1277) se pinta el último fotograma que llega (`nova-cara`, JPEG de Ditto ya al compás de
// la voz) encajado en el 16:9 sobre una copia desenfocada; `nova-cara` con null (el avatar se cayó) vuelve al robot.
(() => {
  const md = navigator.mediaDevices;
  if (!md) return;
  const W = 960, H = 540, FPS = 25;
  const BOCAS = ['cerrada', 'media', 'abierta'];
  let canvas, img = {}, nivel = 0, abrir = 0, parpadeoHasta = 0, proximoParpadeo = 0;
  let cara = null, pedida = 0, pintada = 0;

  document.addEventListener('nova-nivel', (e) => { nivel = e.detail; });
  document.addEventListener('nova-cara', async (e) => {
    const n = ++pedida;
    if (!e.detail) { cara = null; pintada = n; return; }
    const b = await createImageBitmap(e.detail);
    if (n < pintada) { b.close(); return; }  // decodificó después que uno más nuevo
    pintada = n;
    if (cara) cara.close();
    cara = b;
  });

  function iniciar() {
    const cfg = JSON.parse(sessionStorage.getItem('voz-bot') || 'null');
    const base = (cfg ? cfg.ws : 'ws://127.0.0.1:8772').replace(/^ws/, 'http').replace(/\/?$/, '/avatar/');
    for (const b of BOCAS) for (const o of ['abiertos', 'cerrados']) {
      const i = new Image();
      i.crossOrigin = 'anonymous';
      i.src = `${base}boca-${b}_ojos-${o}.png`;
      img[`${b}/${o}`] = i;
    }
    canvas = document.createElement('canvas');
    canvas.width = W; canvas.height = H;
    const ctx = canvas.getContext('2d');
    setInterval(() => dibujar(ctx, performance.now() / 1000), 1000 / FPS);
  }

  function dibujar(ctx, t) {
    if (cara) {
      const lado = H * cara.width / cara.height, x = (W - lado) / 2;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.filter = 'blur(24px) brightness(0.7)';
      ctx.drawImage(cara, 0, (H - W * cara.height / cara.width) / 2, W, W * cara.height / cara.width);
      ctx.filter = 'none';
      ctx.drawImage(cara, x, 0, lado, H);
      return;
    }
    // Boca: sube al instante y baja suave, para que no tiemble entre sílabas.
    abrir = Math.max(nivel, abrir * 0.6);
    const boca = abrir < 0.12 ? 'cerrada' : abrir < 0.45 ? 'media' : 'abierta';
    if (t > proximoParpadeo) { parpadeoHasta = t + 0.15; proximoParpadeo = t + 2.5 + Math.random() * 4; }
    const f = img[`${boca}/${t < parpadeoHasta ? 'cerrados' : 'abiertos'}`];
    if (!f || !f.complete || !f.naturalWidth) return;
    // Reposo: respira (sube y baja) y se balancea un poco; al hablar, un leve cabeceo con la voz.
    const dy = Math.sin(t * 2 * Math.PI / 4) * 6 - abrir * 5;
    const giro = Math.sin(t * 2 * Math.PI / 7) * 0.008;
    const esc = 1.05 + Math.sin(t * 2 * Math.PI / 4) * 0.006;  // >1: el balanceo nunca enseña los bordes
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.translate(W / 2, H / 2 + dy);
    ctx.rotate(giro);
    ctx.scale(esc, esc);
    ctx.drawImage(f, -W / 2, -H / 2, W, H);
  }

  function pista() {
    if (!canvas) iniciar();
    return canvas.captureStream(FPS).getVideoTracks()[0];
  }

  // Meet solo ofrece cámara si enumerateDevices lista una.
  const enumerar = md.enumerateDevices.bind(md);
  md.enumerateDevices = async () => {
    const ds = await enumerar();
    if (ds.some((d) => d.kind === 'videoinput')) return ds;
    const cam = {deviceId: 'nova-avatar', groupId: 'nova-avatar', kind: 'videoinput', label: 'Nova'};
    return [...ds, {...cam, toJSON: () => cam}];
  };

  // Vídeo → el canvas; el audio, si lo piden a la vez, sale del nativo tal cual. Nunca se pide video al nativo.
  const gum = md.getUserMedia.bind(md);
  md.getUserMedia = async (c = {}) => {
    if (!c.video) return gum(c);
    const s = c.audio ? await gum({audio: c.audio}) : new MediaStream();
    s.addTrack(pista());
    return s;
  };
})();

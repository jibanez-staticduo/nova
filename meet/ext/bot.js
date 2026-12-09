// Corre en la página de Meet (mundo MAIN). Solo pilota la reunión: entra, avisa de lo que pasa y sale.
// El audio NO pasa por aquí: Meet usa dispositivos normales de PulseAudio (micrófono «microfono», altavoz «nulo»)
// y meet/puente.py los lleva al motor. Sustituir getUserMedia y engancharse a RTCPeerConnection dejaba al cliente
// de Meet sin audio en ~la mitad de las sesiones (09-11: 2/5 en mac-casa, 0/4 en atlantic). La cámara (solo vídeo)
// es de avatar.js; aquí se enciende antes de entrar y se le reenvían el nivel de voz y, con la cara realista
// (INFRA-1277), los fotogramas JPEG que manda el puente como binario ya al compás de la voz.
// Configuración en el hash de la URL de entrada: #bot=<nombre>&ws=<ws del puente local>
(() => {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get('bot')) sessionStorage.setItem('voz-bot', JSON.stringify({bot: h.get('bot'), ws: h.get('ws')}));
  const cfg = JSON.parse(sessionStorage.getItem('voz-bot') || 'null');
  if (!cfg) return;

  let ws, dentro = false, sala = false;
  const evento = (e) => { try { ws && ws.readyState === 1 && ws.send(JSON.stringify(e)); } catch (_) {} };
  const texto = (n) => (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, n);
  // Con /new el código de sala lo asigna Meet: se lo decimos al motor en cuanto la URL lo lleva (una vez).
  const avisarSala = () => {
    const m = !sala && location.pathname.match(/^\/[a-z]{3}-[a-z]{4}-[a-z]{3}$/);
    if (m && ws && ws.readyState === 1) {
      sala = true;
      evento({evento: 'sala', url: location.origin + location.pathname});
    }
  };

  function conectar() {
    ws = new WebSocket(cfg.ws);
    ws.binaryType = 'blob';
    ws.onopen = () => { evento({evento: 'conectado', dentro}); avisarSala(); };
    ws.onmessage = (m) => {
      if (m.data instanceof Blob) { document.dispatchEvent(new CustomEvent('nova-cara', {detail: m.data})); return; }
      const o = JSON.parse(m.data);
      if (o.cmd === 'robot') document.dispatchEvent(new CustomEvent('nova-cara', {detail: null}));
      else if (o.cmd === 'nivel') document.dispatchEvent(new CustomEvent('nova-nivel', {detail: o.v}));
      else if (o.cmd === 'salir' || o.cmd === 'colgar') salir();
    };
    ws.onclose = () => setTimeout(conectar, 1000);
  }

  function salir() {
    const b = boton(/Leave call/);
    if (b) b.click();
    evento({evento: 'fuera', boton: !!b});
  }

  const boton = (re) => [...document.querySelectorAll('button')].find(
    (b) => re.test((b.getAttribute('aria-label') || '') + ' ' + b.innerText) && !b.disabled);
  // Se entra con el micro ya cogido por Meet, con la cámara del avatar encendida y con nombre, tras 2 s de calma.
  let pedido = false, esperando = 0, listoDesde = 0;
  setInterval(() => {
    avisarSala();
    if (dentro) return;
    // en la sala de espera también hay botón de colgar: dentro es cuando ya no se espera a que te admitan
    if (boton(/Leave call/) && !/Please wait until a meeting host|Asking to be let in|let you in soon/.test(texto(5000))) {
      dentro = true; evento({evento: 'dentro'});
      setTimeout(async () => evento({evento: 'pantalla',  // auditoría: qué ve Meet al entrar
        dispositivos: (await navigator.mediaDevices.enumerateDevices()).map((d) => d.kind + ':' + d.label.slice(0, 30)),
        texto: texto(600)}), 4000);
      return;
    }
    const aviso = boton(/^\s*(Got it|Dismiss)\s*$/); if (aviso) aviso.click();
    const camara = boton(/Turn on camera/); if (camara) camara.click();
    const nombre = document.querySelector('input[placeholder="Your name"]');
    if (nombre && !nombre.value) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(nombre, cfg.bot);
      nombre.dispatchEvent(new Event('input', {bubbles: true}));
    }
    const entrar = boton(/Ask to join|Join now/);
    const listo = entrar && boton(/Turn off microphone/) && (!nombre || nombre.value);
    // auditoría: qué pantalla deja a la espera (sala de espera, rechazo, «nadie respondió»), cada 10 s
    if (pedido && ++esperando % 10 === 0) evento({evento: 'espera', boton: entrar ? entrar.innerText : null, texto: texto(400)});
    if (/You can.t join this video call/.test(texto(5000))) evento({evento: 'rechazado'});
    if (!listo) { listoDesde = 0; return; }
    if (!listoDesde) listoDesde = Date.now();
    if (!pedido && Date.now() - listoDesde >= 2000) { entrar.click(); pedido = true; evento({evento: 'pidiendo_entrar'}); }
  }, 1000);

  conectar();
})();

#!/usr/bin/env python3
"""Adaptador de reunión (contrato v1.1): lleva el audio de PulseAudio al motor y la conversación de vuelta.

Meet usa dispositivos normales: oye por el sink «nulo» y habla por la fuente «microfono» (remap del monitor del sink
«micro»). Aquí: monitor de «nulo» → motor (int16 48 kHz) y motor (float32 24 kHz) → sink «micro». La extensión, que
pilota la página y pone la cámara, se conecta a este proceso (ws://127.0.0.1:8772) y sus eventos van tal cual al motor; las
órdenes salir/colgar vuelven a ella. Emite `rtp` cada 5 s con lo que de verdad se oye (muestras con voz), que es lo
que mira el smoke test. Para la cámara: sirve los fotogramas del avatar en /avatar/ y manda a la página el nivel
de lo que suena por el micro (`{"cmd": "nivel", "v": 0..1}`), con el que ext/avatar.js mueve la boca.
Con la cara realista (INFRA-1277, $NOVA_AVATAR_WS, servicio avatar/): cada frase va también al avatar, su voz se
retiene hasta el primer fotograma (≈0,3 s) y los fotogramas bajan a la página como binario, a 25 fps y al compás de
la voz. Si el avatar no contesta, está ocupado por otra reunión o se cae, la voz sale sin esperar y queda el robot.
"""
import asyncio
import collections
import json
import os
import subprocess
import sys

import aiohttp
from aiohttp import web

MOTOR = os.environ["NOVA_WS"]  # ws://<Service nova>:8080/ws/<sid>
HOLA = {"evento": "hola", "tipo": "reunion", "audio_in": {"codec": "pcm_s16le", "rate": 48000, "channels": 1},
        "audio_out": {"codec": "pcm_f32le", "rate": 24000, "channels": 1}}
BLOQUE = 3840  # 40 ms a 48 kHz int16
UMBRAL = 300  # |muestra| int16 por encima de esto cuenta como sonido (el silencio de Meet es 0)
VOZ_BLOQUE = 1280  # 40 ms a 16 kHz int16: lo que suena por el micro, para la boca del avatar
VOZ_PLENA = 0.15  # RMS (fondo de escala) que ya es boca abierta del todo
AVATAR = os.environ.get("NOVA_AVATAR_WS", "")  # la url la tiene también el pod de 2d: el motor la enciende en marcha
MODO = os.environ.get("NOVA_AVATAR_MODO", "2d")  # con qué vídeo arranca la reunión; `ajuste` lo cambia en marcha
ESPERA_CARA = 1.5  # s: si el primer fotograma no llega en esto, la frase sale sin cara
RETARDO_VOZ = 0.1  # s: de escribir en pacat a que suene en Meet (--latency-msec=60 + Chrome)
FOTOGRAMA = 0.04  # 25 fps


async def conectar(http, url, intentos=20):
    """ws_connect con reintentos: el pod de reunión arranca antes de que la NetworkPolicy cubra su IP y los primeros
    segundos el Service contesta «connection refused» (10-11: dos sesiones seguidas murieron así al arrancar)."""
    for i in range(intentos):
        try:
            return await http.ws_connect(url, max_msg_size=0, heartbeat=20)
        except aiohttp.ClientConnectorError:
            if i == intentos - 1:
                raise
            await asyncio.sleep(1)


def nivel(b: bytes) -> float:
    """0..1 a partir del RMS de un bloque int16: cuánto abre la boca el avatar."""
    m = memoryview(b).cast("h")
    rms = (sum(x * x for x in m) / len(m)) ** 0.5 / 32768
    return round(min(1.0, rms / VOZ_PLENA), 2)


class Puente:
    def __init__(self):
        self.motor = None
        self.pagina = None
        self.play = None
        self.cuenta = {"entra": 0, "muestras": 0, "sale": 0, "pico": 0}
        self.cara = None  # ws al servicio de avatar, mientras está vivo
        self.cara_nombre = os.environ.get("NOVA_CARA", "leila")  # qué cara pide (INFRA-1320)
        self.avatar_tarea = None  # la tarea de avatar(): el motor puede encenderla o apagarla en marcha
        self.http = None  # la sesión de aiohttp de main(), para conectar el avatar cuando toque
        self.reposo = None  # el fotograma de la cara callada
        self.frases = asyncio.Queue()  # (pcm, cola de fotogramas o None) en el orden en que deben sonar
        self.en_avatar = collections.deque()  # colas de las frases que el avatar aún está generando
        self.descartando = False  # tras callar: fotogramas viejos hasta el «callado» del avatar
        self.fin_voz = 0.0  # loop.time() en que acaba de sonar lo ya escrito en pacat
        self.turno = 0  # sube con cada callar: la frase que esperaba su cara ya no suena

    async def reproductor(self):
        self.play = await asyncio.create_subprocess_exec(
            "pacat", "--playback", "-d", "micro", "--format=float32le", "--rate=24000", "--channels=1",
            "--latency-msec=60", stdin=subprocess.PIPE)

    async def subir(self):  # lo que suena en la reunión → motor
        rec = await asyncio.create_subprocess_exec(
            "parec", "-d", "nulo.monitor", "--format=s16le", "--rate=48000", "--channels=1", "--latency-msec=40",
            stdout=subprocess.PIPE)
        while b := await rec.stdout.readexactly(BLOQUE):
            c = self.cuenta
            c["entra"] += len(b)
            m = memoryview(b).cast("h")
            fuertes = sum(1 for x in m if x > UMBRAL or x < -UMBRAL)
            if fuertes:
                c["muestras"] += fuertes
                c["pico"] = max(c["pico"], max(abs(x) for x in m) / 32768)
            await self.motor.send_bytes(b)

    async def medir_voz(self):  # lo que de verdad suena por el micro de Meet → boca del avatar (ext/avatar.js)
        # Del monitor y no de bajar(): el motor manda la frase entera de golpe, y la boca debe ir al ritmo del audio.
        rec = await asyncio.create_subprocess_exec(
            "parec", "-d", "micro.monitor", "--format=s16le", "--rate=16000", "--channels=1", "--latency-msec=40",
            stdout=subprocess.PIPE)
        antes = 0.0
        while b := await rec.stdout.readexactly(VOZ_BLOQUE):
            v = nivel(b)
            if (v or antes) and self.pagina is not None and not self.pagina.closed:
                await self.pagina.send_str(json.dumps({"cmd": "nivel", "v": v}))
            antes = v

    async def informar(self):
        t = 0
        while True:
            await asyncio.sleep(5)
            t += 5
            await self.texto_al_motor({"evento": "rtp", "t_puente": t, **self.cuenta, "pico": round(self.cuenta["pico"], 3)})

    async def texto_al_motor(self, o):
        if self.motor is not None and not self.motor.closed:
            await self.motor.send_str(json.dumps(o))

    async def bajar(self):  # motor → micrófono de Meet; órdenes → página
        async for m in self.motor:
            if m.type == aiohttp.WSMsgType.BINARY:
                self.cuenta["sale"] += len(m.data)
                fotogramas = None
                if self.cara is not None:
                    fotogramas = asyncio.Queue()
                    self.en_avatar.append(fotogramas)
                    try:
                        await self.cara.send_bytes(m.data)
                    except Exception:  # se está cayendo: esta frase va sin cara (avatar() limpia el resto)
                        fotogramas.put_nowait(None)
                self.frases.put_nowait((m.data, fotogramas))
            elif m.type == aiohttp.WSMsgType.TEXT:
                cmd = json.loads(m.data).get("cmd")
                if cmd == "callar":  # corta lo que estaba en cola: otro reproductor, y la cara se calla con la voz
                    self.turno += 1
                    while not self.frases.empty():
                        self.frases.get_nowait()
                    self.fin_voz = 0.0
                    if self.cara is not None:
                        self.descartando = True
                        try:
                            await self.cara.send_str(json.dumps({"cmd": "callar"}))
                        except Exception:
                            pass  # se está cayendo: avatar() vuelve al robot
                    self.cerrar_fotogramas()
                    if self.cara is not None and self.reposo:  # caída la cara, la página ya está en el robot
                        await self.a_pagina(self.reposo)
                    self.play.kill()
                    await self.reproductor()
                elif cmd == "ajuste":  # el motor cambia el vídeo en marcha (INFRA-1320)
                    o = json.loads(m.data)
                    self.ajustar(o.get("avatar"), o.get("cara"))
                elif cmd in ("salir", "colgar") and self.pagina is not None:
                    await self.pagina.send_str(m.data)

    async def reproducir(self):
        """Escribe cada frase en pacat en orden; con cara, cuando llega su primer fotograma (o ESPERA_CARA)."""
        loop = asyncio.get_running_loop()
        while True:
            pcm, fotogramas = await self.frases.get()
            turno, primero = self.turno, None
            if fotogramas is not None:
                t = loop.time()
                # hasta que acabe la frase anterior no hace falta: la espera solo cuenta desde ahí
                espera = max(t, self.fin_voz - RETARDO_VOZ) + ESPERA_CARA - t
                try:
                    primero = await asyncio.wait_for(fotogramas.get(), espera)
                except asyncio.TimeoutError:
                    fotogramas.cancelada = True
                if turno != self.turno:  # la callaron mientras esperaba su cara
                    continue
                await self.texto_al_motor({"evento": "avatar", "modo": "ditto" if primero else "robot",
                                           "espera_s": round(loop.time() - t, 2)})
            ahora = loop.time()
            self.play.stdin.write(pcm)
            inicio = max(ahora + RETARDO_VOZ, self.fin_voz)
            self.fin_voz = inicio + len(pcm) / 4 / 24000
            if primero:
                asyncio.create_task(self.pintar(primero, fotogramas, inicio))

    async def pintar(self, jpg, fotogramas, inicio):
        """Manda a la página el fotograma k a inicio + k·40 ms; si va tarde y ya hay uno más nuevo, lo salta."""
        loop = asyncio.get_running_loop()
        k = 0
        while jpg is not None and not getattr(fotogramas, "cancelada", False):
            falta = inicio + k * FOTOGRAMA - loop.time()
            if falta > 0:
                await asyncio.sleep(falta)
            if falta > -FOTOGRAMA or fotogramas.empty():
                await self.a_pagina(jpg)
            jpg = await fotogramas.get()
            k += 1

    def cerrar_fotogramas(self):
        for q in self.en_avatar:
            q.cancelada = True
            q.put_nowait(None)
        self.en_avatar.clear()

    async def a_pagina(self, jpg):
        if self.pagina is not None and not self.pagina.closed:
            await self.pagina.send_bytes(jpg)

    async def apagar(self, code):
        """Vuelve al robot: se cae la cara o el motor la apaga con `ajuste` (4403: otra reunión la tiene)."""
        self.cara, self.reposo = None, None  # sin reposo: la próxima conexión trae su propia cara callada
        self.cerrar_fotogramas()
        await self.texto_al_motor({"evento": "avatar_fuera", "motivo": code})
        if self.pagina is not None and not self.pagina.closed:
            await self.pagina.send_str(json.dumps({"cmd": "robot"}))

    async def avatar(self, http):
        """La cara realista: conecta, recibe fotogramas por frase y, si se cae o el motor la apaga, vuelve al robot."""
        cara = None
        code = None
        try:
            async with await conectar(http, AVATAR, intentos=10) as cara:
                await cara.send_str(json.dumps({"evento": "hola", "cara": self.cara_nombre}))
                async for m in cara:
                    if m.type == aiohttp.WSMsgType.BINARY:
                        if self.reposo is None:  # el primero tras «listo»: la cara en reposo
                            self.reposo = m.data
                            self.cara = cara
                            await self.a_pagina(m.data)
                        elif self.en_avatar and not self.descartando:
                            self.en_avatar[0].put_nowait(m.data)
                    elif m.type == aiohttp.WSMsgType.TEXT:
                        e = json.loads(m.data)
                        if e["evento"] == "listo":
                            await self.texto_al_motor({**e, "evento": "avatar_listo"})
                        elif e["evento"] == "fin_frase" and self.en_avatar:
                            self.en_avatar.popleft().put_nowait(None)
                        elif e["evento"] == "callado":
                            self.descartando = False
                code = cara.close_code
        except (Exception, asyncio.CancelledError) as e:  # no contesta, no resuelve, se cae o la apagan
            code = repr(e)
            raise
        finally:  # CancelledError no lo atrapa un `except Exception`: al apagarla también hay que dejar el robot
            if self.cara is None or self.cara is cara:  # si el motor ya encendió otra, esa es la activa: no la pisa
                await self.apagar(code)

    def ajustar(self, avatar: str, cara: str):
        """El vídeo que pide el motor con la sesión en marcha (INFRA-1320): robot o cara, y cuál."""
        otra_cara = bool(cara) and cara != self.cara_nombre
        self.cara_nombre = cara or self.cara_nombre
        viva = self.avatar_tarea is not None and not self.avatar_tarea.done()
        if avatar == "3d":
            if viva and otra_cara:  # la foto se registra con Ditto: para cambiar de cara hay que reconectar
                self.avatar_tarea.cancel()
                viva = False
            if AVATAR and not viva:
                self.avatar_tarea = asyncio.create_task(self.avatar(self.http))
        elif viva:
            self.avatar_tarea.cancel()  # su finally llama a apagar(): la página vuelve al robot

    async def ws_pagina(self, req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.pagina = ws
        if self.cara is not None and self.reposo:  # Chrome llega después que el avatar
            await ws.send_bytes(self.reposo)
        async for m in ws:
            if m.type == aiohttp.WSMsgType.TEXT:
                await self.texto_al_motor(json.loads(m.data))
        return ws


async def main():
    p = Puente()
    app = web.Application()
    app.router.add_get("/", p.ws_pagina)
    # Los fotogramas del avatar, para el canvas de la página: con CORS o el canvas queda «tainted» y no hay vídeo.
    app.router.add_static("/avatar/", "/opt/avatar")

    async def cors(_req, resp):
        resp.headers["Access-Control-Allow-Origin"] = "*"
    app.on_response_prepare.append(cors)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8772).start()
    async with aiohttp.ClientSession() as http, await conectar(http, MOTOR) as motor:
        p.motor, p.http = motor, http
        await motor.send_str(json.dumps(HOLA))
        await p.reproductor()
        tareas = [asyncio.create_task(x) for x in (p.subir(), p.informar(), p.medir_voz(), p.reproducir())]
        p.ajustar(MODO, None)  # con avatar:"2d" la sesión arranca en robot; la enciende el 3d (INFRA-1277)
        await p.bajar()  # el motor cerró: se acaba la sesión y el pod
        for t in tareas:
            t.cancel()
        if p.avatar_tarea is not None:
            p.avatar_tarea.cancel()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

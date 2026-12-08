#!/usr/bin/env python3
"""nova-avatar (INFRA-1277): la cara realista de Nova en Meet, con Ditto TensorRT en la RTX del nodo ubuntu.

Un websocket (/ws) para el puente de UNA reunión a la vez: la tarjeta da para un avatar a 25 fps, no para dos. Otra
reunión que llegue recibe 4403 y su puente se queda con el robot 2D. Protocolo:
  puente → {"evento": "hola", "cara"}      servicio → {"evento": "listo", "carga_s", "cara"} + un JPEG: la cara en reposo
                                        (cara es un png de /opt/caras; si no está, se sirve la suya — INFRA-1320)
  puente → binario: una frase PCM f32 24 kHz    servicio → un JPEG por fotograma (25 fps) + {"evento": "fin_frase"}
  puente → {"cmd": "callar"}                servicio → {"evento": "callado"} cuando ya no sale nada de antes
Las frases se generan en orden, una tras otra. La GPU solo se ocupa mientras hay reuniones: el proceso de Ditto
(ditto.py) se arranca con el primer hola y se mata tras AVATAR_INACTIVO_S sin sesión, para que ComfyUI, que comparte
la tarjeta, recupere la VRAM.
"""
import asyncio
import json
import logging
import multiprocessing as mp
import os
import re
import threading
import time

from aiohttp import WSMsgType, web

CARA = os.environ.get("AVATAR_CARA", "/opt/caras/leila.png")
CARAS = os.path.dirname(CARA) or "/opt/caras"  # aquí están los png de las caras que se pueden pedir
CARA_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
INACTIVO_S = float(os.environ.get("AVATAR_INACTIVO_S", "300"))
log = logging.getLogger("nova-avatar")


def _ruta(cara: str) -> str:
    """El png de la cara que pide el puente; si no está entre las del servicio, la suya (INFRA-1320)."""
    r = os.path.join(CARAS, f"{cara}.png")
    return r if CARA_RE.fullmatch(cara or "") and os.path.isfile(r) else CARA


class Ditto:
    """El proceso hijo con la GPU y una cola asyncio con lo que devuelve."""

    def __init__(self, cara: str):
        ctx = mp.get_context("spawn")
        self.entrada, self.salida, self.parar = ctx.Queue(), ctx.Queue(), ctx.Event()
        self.cara = cara  # cambiar de cara vuelve a cargar Ditto (0,15 s registrar la foto)
        import ditto
        self.proc = ctx.Process(target=ditto.trabajar, args=(self.entrada, self.salida, self.parar, cara), daemon=True)
        self.mensajes = asyncio.Queue()

    async def arrancar(self):
        self.proc.start()
        loop = asyncio.get_running_loop()

        def leer():  # hilo: de la cola del proceso a la del bucle
            while True:
                try:
                    m = self.salida.get()
                except (EOFError, OSError):
                    m = ("error", "el proceso de Ditto murió")
                loop.call_soon_threadsafe(self.mensajes.put_nowait, m)
                if m[0] == "error":
                    return
        threading.Thread(target=leer, daemon=True).start()
        return await self.mensajes.get()

    def vivo(self):
        return self.proc.is_alive()

    def cerrar(self):
        self.proc.kill()
        self.proc.join(5)


class Servicio:
    def __init__(self, fabrica=Ditto):
        self.fabrica = fabrica
        self.ditto = None
        self.reposo = b""
        self.carga_s = 0.0
        self.ocupado = False
        self.ultimo = time.monotonic()
        self.cargando = asyncio.Lock()
        self.huerfanas = 0  # frases cortadas por una sesión que se fue: su «fin» aún está por llegar

    async def preparar(self, cara: str):
        async with self.cargando:
            if self.ditto is None or not self.ditto.vivo() or self.ditto.cara != cara:
                d = self.fabrica(cara)  # otra cara: se recarga (la foto se registra una vez por proceso)
                tipo, *datos = await d.arrancar()
                if tipo != "listo":
                    d.cerrar()
                    raise RuntimeError(datos[0] if datos else tipo)
                self.ditto, (self.carga_s, self.reposo) = d, datos
                log.info("Ditto cargado en %.1f s", self.carga_s)
            return self.ditto

    async def descargar_si_inactivo(self):
        while True:
            await asyncio.sleep(min(30, INACTIVO_S))
            if self.ditto and not self.ocupado and time.monotonic() - self.ultimo > INACTIVO_S:
                log.info("sin reuniones %.0f s: se descarga Ditto y se libera la VRAM", INACTIVO_S)
                self.ditto.cerrar()
                self.ditto = None

    async def recibir(self, d):
        """El siguiente mensaje del proceso; si muere sin decir nada (OOM, desalojo), un error."""
        while True:
            try:
                return await asyncio.wait_for(d.mensajes.get(), 10)
            except asyncio.TimeoutError:
                if not d.vivo():
                    return ("error", "el proceso de Ditto murió")

    async def ws(self, req):
        ws = web.WebSocketResponse(max_msg_size=0, heartbeat=20)
        await ws.prepare(req)
        if self.ocupado:
            await ws.close(code=4403, message=b"ocupado: otra reunion tiene el avatar")
            return ws
        self.ocupado = True
        try:
            await self.sesion(ws)
        finally:
            self.ocupado = False
            self.ultimo = time.monotonic()
        return ws

    async def sesion(self, ws):
        hola = await ws.receive(timeout=30)
        if hola.type != WSMsgType.TEXT or json.loads(hola.data).get("evento") != "hola":
            await ws.close(code=4400, message=b"falta hola")
            return
        cara = _ruta(str(json.loads(hola.data).get("cara") or ""))  # sin la cara pedida, la del servicio
        try:
            d = await self.preparar(cara)
        except Exception as e:
            log.error("Ditto no arranca: %s", e)
            await ws.close(code=1011, message=str(e)[:100].encode())
            return
        await ws.send_str(json.dumps({"evento": "listo", "carga_s": self.carga_s,
                                      "cara": os.path.splitext(os.path.basename(cara))[0]}))
        await ws.send_bytes(self.reposo)
        frases = asyncio.Queue()
        estado = {"en_curso": False, "callado": False}

        async def generar():
            while True:
                pcm = await frases.get()
                while self.huerfanas:  # lo que quedó de la sesión anterior no es de esta
                    if (await self.recibir(d))[0] in ("fin", "error"):
                        self.huerfanas -= 1
                estado["en_curso"] = True
                d.entrada.put(pcm)
                while (m := await self.recibir(d))[0] == "jpg":
                    if not estado["callado"]:
                        await ws.send_bytes(m[1])
                if m[0] == "error":
                    await ws.close(code=1011, message=m[1][:100].encode())
                    return
                estado["en_curso"] = False
                if estado["callado"]:
                    estado["callado"] = False
                    await ws.send_str(json.dumps({"evento": "callado"}))
                else:
                    await ws.send_str(json.dumps({"evento": "fin_frase", "fotogramas": m[1]}))

        tarea = asyncio.create_task(generar())
        try:
            async for m in ws:
                if m.type == WSMsgType.BINARY:
                    await frases.put(m.data)
                elif m.type == WSMsgType.TEXT and json.loads(m.data).get("cmd") == "callar":
                    while not frases.empty():
                        frases.get_nowait()
                    if estado["en_curso"]:
                        estado["callado"] = True  # generar() manda «callado» al acabar la frase cortada
                        d.parar.set()
                    else:
                        await ws.send_str(json.dumps({"evento": "callado"}))
        finally:
            tarea.cancel()
            if estado["en_curso"]:  # se fue a mitad de frase: que no se quede generando para nadie
                d.parar.set()
                self.huerfanas += 1

    async def salud(self, _req):
        return web.json_response({"cargado": self.ditto is not None, "ocupado": self.ocupado})


def app(servicio: Servicio | None = None) -> web.Application:
    s = servicio or Servicio()
    a = web.Application()
    a.router.add_get("/ws", s.ws)
    a.router.add_get("/healthz", s.salud)

    async def vigilar(_a):
        t = asyncio.create_task(s.descargar_si_inactivo())
        yield
        t.cancel()
        if s.ditto:
            s.ditto.cerrar()
    a.cleanup_ctx.append(vigilar)
    return a


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    web.run_app(app(), port=int(os.environ.get("PORT", "8090")))

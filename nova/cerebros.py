"""Cerebros del motor: la cadena STT → LLM → TTS con los servicios del clúster (`CerebroCadena`) y el CLI de Claude
encima de ella (`cli.CerebroCLI`, INFRA-1382).

`turnos = "engine"`: el motor lleva los turnos (VAD, interrupción, asentimientos) y el cerebro solo transcribe,
piensa y pone voz. Un cerebro voz a voz (INFRA-1221) declarará `turnos = "proveedor"`.
"""
import asyncio
import contextlib
import io
import json
import os
import re
import time
from typing import AsyncIterator

import aiohttp
import numpy as np
import soundfile as sf

SR = 24000
# INFRA-1243: por el alias de LiteLLM y no directo a stt-turbo: cuando ComfyUI coge la RTX, stt-turbo queda a 0 y el
# Router cae al respaldo de mac-casa (`stt-turbo-mac`). Misma key que el LLM.
STT_URL = os.environ.get("NOVA_STT_URL", "http://litellm.litellm.svc.cluster.local:4000/v1/audio/transcriptions")
STT_MODELO = os.environ.get("NOVA_STT_MODELO", "stt-turbo")
TTS_URL = os.environ.get("NOVA_TTS_URL", "http://omnivoice-tts.llm.svc.cluster.local:8000/v1/audio/speech")
LLM_URL = os.environ.get("NOVA_LLM_URL", "http://litellm.litellm.svc.cluster.local:4000/v1/chat/completions")
LLM_KEY = os.environ.get("NOVA_LLM_KEY", "")
# Cada cerebro corre su carrera (sus modelos a la vez, habla el primero que dé texto): el rápido, Haiku 5.5 por API
# key de pago (0,61 s al primer token, medido el 10-11) contra Alibaba; el largo, que piensa, el residente (key nova,
# prioridad -30; INFRA-1251; de 0,3 s a 17 s según su cola) contra Alibaba.
MODELOS = {"rapido": ("anthropic-haiku-5-5", "alibaba-q38-flash"), "largo": ("qwen38-flash-next", "alibaba-q38-flash")}
# INFRA-1248 (veredicto de security, C1): con un banco cargado, nada sale del clúster; solo el residente
LOCAL = "qwen38-flash-next"
# Los que se pueden elegir para el cerebro rápido (`modelo` de la sesión o del perfil; Dani, 10-11): los que la key
# `nova` deja pedir. Otro modelo aquí = darlo también de alta en esa key.
ELEGIBLES = ("anthropic-haiku-5-5", "alibaba-q38-flash", LOCAL)
ESPERA_S = 15.0
# Presupuesto del cerebro largo, que solo se escucha tras la coletilla del rápido (o cuando este falló): ahí no hay
# primer token que proteger, y al residente le sobran los 15 s con su cola (medido 11-11: 10,9 s el primer token,
# 24 s en total el resumen de un recall). Cortarlo era un «no puedo contestar» después de haber oído «déjame mirarlo».
ESPERA_TRAS_S = 40.0
SIGUE = "[SIGUE]"
# Idiomas que Nova entiende y contesta: el de la frase lo detecta whisper. En ruso, voz nativa (Dani, 10-11); en
# inglés, la muestra inglesa de daniel si la voz es daniel.
IDIOMAS = {"es": "castellano", "en": "inglés", "ru": "ruso"}
# Lo que whisper se inventa con ruido o silencio (medido en Meet el 10-11): no es nadie hablando.
ALUCINACIONES = {"gracias", "muchas gracias", "thank you", "thanks for watching", "you", "oh"}
# Cerebro rápido (sin pensar): contesta ya o dice una coletilla y pasa la palabra al largo, que piensa en paralelo
# desde el principio del turno (Dani, 10-11).
RAPIDO = (" Si puedes contestar bien en una o dos frases sin pensar, hazlo. Si la pregunta pide cálculo, datos, "
          "razonar o una respuesta larga, contesta SOLO con una coletilla breve y natural (como «A ver, déjame "
          f"pensarlo.») seguida de {SIGUE}.")
# INFRA-1245: con herramientas, lo que pide consultarlas también pasa al largo, que es quien las tiene
CONSULTA = (" Si la respuesta necesita consultar la memoria, Jira, Confluence o internet, contesta SOLO con una "
            f"coletilla breve (como «Déjame mirarlo.») seguida de {SIGUE}.")
MINIMO = 40  # caracteres por envío al TTS; menos sale robótico (INFRA-1252)
VUELTAS = 3  # rondas de herramientas por turno; luego contesta con lo que tenga


class CerebroCadena:
    turnos = "engine"

    def __init__(self, http: aiohttp.ClientSession, voz: str, contexto_asr: str, ev, idioma: str = "es", caja=None,
                 modelo: str = ""):
        self.http, self.voz, self.contexto_asr, self.ev, self.idioma = http, voz, contexto_asr, ev, idioma
        self.caja = caja  # herramientas.Caja del perfil de la sesión, o None
        self.modelo = modelo  # el elegido para el cerebro rápido; vacío = la carrera de MODELOS

    def _voz(self) -> str:
        return {"ru": "ru_native", "en": "daniel_en" if self.voz == "daniel" else self.voz}.get(self.idioma, self.voz)

    async def transcribir(self, pcm24: np.ndarray) -> str:
        buf = io.BytesIO()
        sf.write(buf, pcm24, SR, format="WAV", subtype="PCM_16")
        form = aiohttp.FormData()
        form.add_field("file", buf.getvalue(), filename="frase.wav", content_type="audio/wav")
        for k, v in (("model", STT_MODELO), ("response_format", "verbose_json"), ("prompt", self.contexto_asr)):
            form.add_field(k, v)
        async with self.http.post(STT_URL, data=form, headers={"Authorization": f"Bearer {LLM_KEY}"}) as r:
            r.raise_for_status()
            d = await r.json()
        texto, idioma = (d.get("text") or "").strip(), d.get("language")
        limpio = re.sub(r"[^\w ]", "", texto.lower()).strip()
        segs = d.get("segments") or []
        if not limpio:
            return ""
        if (limpio in ALUCINACIONES or limpio in re.sub(r"[^\w ]", "", self.contexto_asr.lower())
                or (segs and all((x.get("no_speech_prob") or 0) > 0.6 for x in segs))):
            self.ev("descartada", texto=texto)
            return ""
        if idioma in IDIOMAS and not _coherente(idioma, texto):
            # whisper con ruido inventa frases en castellano etiquetadas como inglés («¿Qué es la creación?», 10-11)
            self.ev("descartada", texto=texto, idioma=idioma)
            return ""
        if idioma in IDIOMAS and idioma != self.idioma and (idioma == "ru" or len(texto.split()) >= 3):
            self.idioma = idioma
            self.ev("idioma", idioma=idioma, voz=self._voz())
        return texto

    async def hablar(self, texto: str) -> np.ndarray:
        body = {"input": texto, "voice": self._voz(), "language": self.idioma, "response_format": "wav"}
        async with self.http.post(TTS_URL, json=body) as r:
            r.raise_for_status()
            a, sr = sf.read(io.BytesIO(await r.read()), dtype="float32")
        assert sr == SR, f"TTS devolvió {sr} Hz"
        return a if a.ndim == 1 else a.mean(axis=1)

    async def _abrir(self, modelo: str, mensajes: list[dict], pensar: str, tools=None):
        """(stream, primera línea con texto) o, si el modelo pide herramientas, (None, [tool_calls])."""
        body = {"model": modelo, "stream": True, "max_tokens": 400, "messages": mensajes}
        if not modelo.startswith("anthropic-"):  # Haiku no piensa salvo que se le pida: no lleva el parámetro
            body["reasoning_effort"] = pensar
        elif isinstance(mensajes[-1].get("content"), str):  # Haiku solo cachea con marca; la del último lo cubre todo
            u = mensajes[-1]
            body["messages"] = [*mensajes[:-1], {**u, "content": [
                {"type": "text", "text": u["content"], "cache_control": {"type": "ephemeral"}}]}]
        if tools:
            body["tools"] = tools
        r = await self.http.post(LLM_URL, json=body, headers={"Authorization": f"Bearer {LLM_KEY}"})
        if r.status != 200:
            raise aiohttp.ClientResponseError(r.request_info, (), status=r.status, message=(await r.text())[:200])
        llamadas: dict[int, dict] = {}
        try:
            async for linea in r.content:
                if not llamadas and _texto(linea):  # con pensar, las primeras líneas son razonamiento
                    return r, linea
                for c in _tool_calls(linea):  # llegan a trozos: id y nombre en el primero, argumentos repartidos
                    x = llamadas.setdefault(c.get("index", 0), {"id": "", "type": "function",
                                                                "function": {"name": "", "arguments": ""}})
                    x["id"] = c.get("id") or x["id"]
                    f = c.get("function") or {}
                    x["function"]["name"] += f.get("name") or ""
                    x["function"]["arguments"] += f.get("arguments") or ""
        except BaseException:
            r.close()
            raise
        r.close()
        if llamadas:
            return None, [llamadas[i] for i in sorted(llamadas)]
        raise aiohttp.ClientPayloadError("stream sin texto")

    async def _carrera(self, mensajes: list[dict], pensar: str, cerebro: str, tools=None, espera=ESPERA_S):
        """Los modelos del cerebro a la vez: gana el primer texto (o petición de herramientas) y el otro se cierra."""
        t = time.monotonic()
        modelos = ((LOCAL,) if self.caja else (self.modelo,) if cerebro == "rapido" and self.modelo
                   else MODELOS[cerebro])
        tareas = {asyncio.create_task(self._abrir(m, mensajes, pensar, tools)): m for m in modelos}
        pendientes, ganador = set(tareas), None
        try:
            while pendientes and ganador is None:
                hechas, pendientes = await asyncio.wait(pendientes, timeout=espera - (time.monotonic() - t),
                                                        return_when=asyncio.FIRST_COMPLETED)
                if not hechas:
                    break
                for h in hechas:
                    if h.exception() is not None:
                        self.ev("salto", desde=tareas[h], cerebro=cerebro, motivo=type(h.exception()).__name__)
                    elif ganador is None:
                        ganador = h
            if ganador is None:
                raise RuntimeError(f"ni el residente ni Alibaba contestan ({cerebro})")
            self.ev("primer_token", modelo=tareas[ganador], cerebro=cerebro, ttft_s=round(time.monotonic() - t, 2))
            return ganador.result()
        finally:  # el perdedor se corta: si aún espera, se cancela; si ya abrió stream, se cierra
            for x in tareas:
                if x is ganador:
                    continue
                if not x.done():
                    x.cancel()
                elif not x.cancelled() and x.exception() is None and x.result()[0] is not None:
                    x.result()[0].close()

    async def _largo(self, mensajes: list[dict]):
        """El cerebro que piensa; con herramientas, las usa hasta VUELTAS rondas antes de contestar."""
        tools = await self.caja.tools() if self.caja else None
        # A esta carrera se la escucha solo si el rápido ya soltó «Déjame mirarlo» o si se quedó mudo: en los dos casos
        # no hay primer token que proteger, y el residente tarda hasta 17 s en darlo (cola medida 11-11: 10,9 s).
        for _ in range(VUELTAS if tools else 0):
            r, x = await self._carrera(mensajes, "low", "largo", tools, ESPERA_TRAS_S)
            if r is not None:
                return r, x
            salidas = await asyncio.gather(*(self.caja.llamar(c["function"]["name"], _args(c)) for c in x))
            mensajes = [*mensajes, {"role": "assistant", "content": None, "tool_calls": x},
                        *({"role": "tool", "tool_call_id": c["id"], "content": o} for c, o in zip(x, salidas))]
        return await self._carrera(mensajes, "low", "largo", None, ESPERA_TRAS_S)

    async def _largo_texto(self, mensajes: list[dict]) -> AsyncIterator[str]:
        """El «pensar» de un turno, en trozos de texto. `CerebroCLI` (INFRA-1382) cambia solo esto."""
        r, primera = await self._largo(mensajes)
        async for frase in _por_frases(r, primera):
            yield frase

    async def frases(self, mensajes: list[dict]):
        """La respuesta en streaming, frase a frase: la del cerebro rápido y, si pide tiempo, la del largo."""
        idioma = f" Responde siempre en {IDIOMAS[self.idioma]}."
        sistema = mensajes[0]["content"] + idioma
        rapido = [{**mensajes[0], "content": sistema + RAPIDO + (CONSULTA if self.caja else "")}, *mensajes[1:]]
        gen = self._largo_texto([{**mensajes[0], "content": sistema}, *mensajes[1:]])
        arranque = asyncio.create_task(_primera(gen))  # el largo arranca ya, en paralelo con el rápido
        try:
            try:
                r, primera = await self._carrera(rapido, "none", "rapido")
            except RuntimeError as e:  # con caja solo corre el residente (C1): si su cola lo deja mudo, habla el largo
                self.ev("salto", desde="rapido", a="largo", motivo=str(e))
                r = None
            sigue = r is None
            if r is not None:
                async for frase in _por_frases(r, primera):
                    if SIGUE in frase:
                        sigue = True
                        frase = frase.replace(SIGUE, "").strip()
                    if frase:
                        yield frase
                    if sigue:
                        break
            if not sigue:
                return
            if (frase := await arranque) is None:
                return
            yield frase
            async for frase in gen:
                yield frase
        finally:
            if not arranque.done():
                arranque.cancel()
            elif not arranque.cancelled():
                arranque.exception()  # el fallo ya se propagó al consumirlo; aquí se retira el que sobra
            with contextlib.suppress(RuntimeError):  # un __anext__ cancelado ya cerró el generador
                await gen.aclose()

    async def warm(self, mensajes: list[dict]) -> None:
        """DGX-1948: prefilla el alma en los modelos de los DOS cerebros antes de que el usuario hable. Una petición
        mínima por modelo (un token, sin tools) con el prefijo exacto de cada cerebro (frases); best-effort: el fallo
        se traga. `caja` siempre vacía aquí (la fachada es modo lectura), así que el largo corre su carrera normal."""
        base = mensajes[0]["content"] + f" Responde siempre en {IDIOMAS[self.idioma]}."
        rapido = (self.modelo,) if self.modelo else MODELOS["rapido"]
        planes = [(m, base + RAPIDO) for m in rapido] + [(m, base) for m in MODELOS["largo"]]

        async def uno(m, sistema):
            body = {"model": m, "max_tokens": 1, "stream": False, "messages": [
                {"role": "system", "content": sistema}, {"role": "user", "content": "hola"}]}
            if not m.startswith("anthropic-"):
                body["reasoning_effort"] = "none"
            try:
                async with self.http.post(LLM_URL, json=body, headers={"Authorization": f"Bearer {LLM_KEY}"},
                                          timeout=aiohttp.ClientTimeout(total=15)) as r:
                    await r.read()
            except Exception:  # noqa: BLE001 — calentar es best-effort, jamás un turno fallido
                pass

        await asyncio.gather(*(uno(m, s) for m, s in planes))


def _coherente(idioma: str, texto: str) -> bool:
    """¿Cuadra el texto con el idioma que dice whisper? Cirílico solo en ruso; ¿¡ñ y tildes, nunca en inglés."""
    t = texto.lower()
    cir, es = bool(re.search(r"[а-яё]", t)), bool(re.search(r"[¿¡ñáéíóú]", t))
    return {"ru": cir, "en": not cir and not es, "es": not cir}[idioma]


def _delta(l: bytes) -> dict:
    if not l.startswith(b"data: ") or l.strip() == b"data: [DONE]":
        return {}
    return ((json.loads(l[6:]).get("choices") or [{}])[0].get("delta") or {})


def _texto(l: bytes) -> str:
    return _delta(l).get("content") or ""


def _tool_calls(l: bytes) -> list[dict]:
    return _delta(l).get("tool_calls") or []


def _args(c: dict) -> dict:
    try:
        return json.loads(c["function"]["arguments"] or "{}")
    except json.JSONDecodeError:
        return {}


async def _primera(gen) -> str | None:
    """La primera frase del largo (arranca en paralelo con el rápido), o None si se acabó sin dar ninguna."""
    try:
        return await gen.__anext__()
    except StopAsyncIteration:
        return None


async def _en_frases(trozos) -> AsyncIterator[str]:
    """El criterio de frase, compartido por el stream del LLM y por los deltas del CLI (INFRA-1382)."""
    buf = ""
    async for t in trozos:
        buf += t
        # una frase sale en cuanto acaba («10.063» no corta: tras el punto no hay espacio), pero no sola si es
        # corta: OmniVoice estropea las de ≤30 caracteres sueltas (42 de 54) y pegadas a la siguiente no (INFRA-1252)
        while m := next((m for m in re.finditer(r"[.!?…:;]\s", buf) if m.end() >= MINIMO), None):
            yield buf[:m.end()].strip()
            buf = buf[m.end():]
    if buf.strip():
        yield buf.strip()


async def _trozos(r, primera: bytes):
    yield _texto(primera)
    async for linea in r.content:
        yield _texto(linea)


async def _por_frases(r, primera: bytes):
    try:
        async for frase in _en_frases(_trozos(r, primera)):
            yield frase
    finally:
        r.close()

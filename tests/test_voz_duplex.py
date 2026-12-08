"""Facade OpenAI-compatible para el frontend de voz speech-to-speech (DGX-1886): el cerebro piensa, el frontend habla.

El system del frontend se sustituye por el soul de Nova (+ VOZ_ALTA), caja=None siempre (lectura, sin gate de
escritura), y cada frase de CerebroCadena.frases sale como un chunk SSE (o una respuesta JSON si no hay stream).
"""
import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

from nova import app as nova
from nova import cerebros


def correr(prueba):
    async def main():
        async with TestClient(TestServer(nova.app())) as c:
            await prueba(c)
    asyncio.run(main())


def test_stream_sustituye_system_y_caja_none(monkeypatch):
    visto = {}

    async def frases(self, mensajes):
        visto["mensajes"], visto["caja"] = mensajes, self.caja
        for f in ["Hola, soy Nova.", "Te ayudo en una frase."]:
            yield f

    monkeypatch.setattr(cerebros.CerebroCadena, "frases", frases)

    async def prueba(c):
        r = await c.post("/v1/chat/completions", json={
            "model": "nova", "stream": True,
            "messages": [{"role": "system", "content": "voice frontend persona"},
                         {"role": "user", "content": "hola"}]})
        assert r.status == 200
        assert r.headers["Content-Type"].startswith("text/event-stream")
        cuerpo = await r.text()
        assert cuerpo.endswith("data: [DONE]\n\n")
        chunks = [json.loads(l[6:]) for l in cuerpo.splitlines()
                  if l.startswith("data: ") and l != "data: [DONE]"]
        assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
        texto = "".join(ch["choices"][0]["delta"].get("content", "") for ch in chunks)
        assert "Hola, soy Nova." in texto and "Te ayudo en una frase." in texto
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
        # el soul de Nova (+ la ley AI Act) sustituye al system del frontend; solo user/assistant pasan
        assert visto["mensajes"][0]["role"] == "system"
        assert "inteligencia artificial" in visto["mensajes"][0]["content"]
        assert visto["mensajes"][1:] == [{"role": "user", "content": "hola"}]
        assert visto["caja"] is None
    correr(prueba)


def test_no_stream_devuelve_json(monkeypatch):
    async def frases(self, mensajes):
        yield "Una frase."
    monkeypatch.setattr(cerebros.CerebroCadena, "frases", frases)

    async def prueba(c):
        r = await c.post("/v1/chat/completions", json={
            "model": "nova", "stream": False, "messages": [{"role": "user", "content": "hola"}]})
        assert r.status == 200
        d = await r.json()
        assert d["object"] == "chat.completion"
        assert d["choices"][0]["message"]["content"] == "Una frase."
        assert d["choices"][0]["finish_reason"] == "stop"
    correr(prueba)


def test_perfil_desconocido_cae_al_default(monkeypatch):
    visto = {}

    async def frases(self, mensajes):
        visto["system"] = mensajes[0]["content"]
        yield "Vale."
    monkeypatch.setattr(cerebros.CerebroCadena, "frases", frases)

    async def prueba(c):
        r = await c.post("/v1/chat/completions", json={
            "model": "no-existe", "stream": False, "messages": [{"role": "user", "content": "hola"}]})
        assert r.status == 200  # cae al perfil nova, no 400
        assert "inteligencia artificial" in visto["system"]
    correr(prueba)


def test_warm_encola_el_alma_y_responde_204(monkeypatch):
    visto = {}

    async def warm(self, mensajes):
        visto["system"], visto["caja"] = mensajes[0]["content"], self.caja
    monkeypatch.setattr(cerebros.CerebroCadena, "warm", warm)

    async def prueba(c):
        r = await c.post("/warm", json={"model": "nova"})
        assert r.status == 204  # responde sin esperar el calentado (corre en tarea de fondo)
        await asyncio.gather(*nova._warm_tasks)
        assert "inteligencia artificial" in visto["system"]  # el soul de Nova, no el system del frontend
        assert visto["caja"] is None
    correr(prueba)


class _Resp:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def read(self):
        return b"{}"


class _Http:
    def __init__(self):
        self.calls = []

    def post(self, url, json=None, **kw):
        self.calls.append(json)
        return _Resp()


def test_warm_prefilla_el_prefijo_exacto_de_los_dos_cerebros():
    http = _Http()
    cr = cerebros.CerebroCadena(http, "daniel", "", lambda *a, **k: None, "es", None, "")
    asyncio.run(cr.warm([{"role": "system", "content": "SOUL"}]))
    por_modelo = {(c["model"], c["messages"][0]["content"]) for c in http.calls}
    base = "SOUL Responde siempre en castellano."
    # rápido: cada modelo con el sufijo RAPIDO; largo: el residente con el sistema sin RAPIDO
    assert ("anthropic-haiku-5-5", base + cerebros.RAPIDO) in por_modelo
    assert ("qwen38-flash-next", base) in por_modelo
    for c in http.calls:
        assert c["max_tokens"] == 1 and c["stream"] is False and "tools" not in c
        # Haiku no lleva reasoning_effort; el resto sí, apagado
        assert ("reasoning_effort" not in c) == c["model"].startswith("anthropic-")

"""Cerebro rápido + largo: la coletilla con [SIGUE] encadena la respuesta larga; sin ella, la larga se descarta."""
import asyncio
import json

from nova.cerebros import CerebroCadena


class Stream:
    def __init__(self, trozos):
        self.lineas = [b"data: " + json.dumps({"choices": [{"delta": {"content": t}}]}).encode() for t in trozos]
        self.closed = False

    @property
    def content(self):
        async def gen():
            for l in self.lineas[1:]:
                yield l
        return gen()

    def close(self):
        self.closed = True


def cerebro(rapido, largo):
    c = CerebroCadena(None, "daniel", "", lambda *a, **k: None)
    streams = {"rapido": Stream(rapido), "largo": Stream(largo)}

    async def carrera(mensajes, pensar, nombre, tools=None, espera=0):
        assert ("[SIGUE]" in mensajes[0]["content"]) == (nombre == "rapido")
        assert "Responde siempre en castellano." in mensajes[0]["content"]
        if nombre == "rapido":
            await asyncio.sleep(0.01)  # el largo ya abrió su stream: hay que cerrarlo, no solo cancelarlo
        return streams[nombre], streams[nombre].lineas[0]
    c._carrera = carrera
    return c, streams


async def todo(c):
    return [f async for f in c.frases([{"role": "system", "content": "Eres Nova."}, {"role": "user", "content": "x"}])]


def test_coletilla_encadena_la_larga():
    c, _ = cerebro(["A ver, déjame ", "pensarlo. ", "[SIGUE]"], ["Son ", "diez mil sesenta y tres. ", "Listo."])
    assert asyncio.run(todo(c)) == ["A ver, déjame pensarlo.", "Son diez mil sesenta y tres. Listo."]


def test_respuesta_corta_descarta_la_larga():
    c, s = cerebro(["Hola, ", "¿qué tal?"], ["No debería oírse."])
    assert asyncio.run(todo(c)) == ["Hola, ¿qué tal?"]
    assert s["largo"].closed


def test_voz_por_idioma():
    c = CerebroCadena(None, "daniel", "", None)
    assert c._voz() == "daniel"
    c.idioma = "en"
    assert c._voz() == "daniel_en"
    c.idioma = "ru"
    assert c._voz() == "ru_native"


def test_idioma_y_alucinaciones():
    from nova.cerebros import _coherente
    assert not _coherente("en", "¿Qué es la creación?")  # la alucinación medida: castellano etiquetado inglés
    assert _coherente("en", "What time is it now?")
    assert _coherente("ru", "Привет, как дела?") and not _coherente("ru", "hola que tal")
    assert _coherente("es", "¿Qué hora es?") and not _coherente("es", "Привет")


def test_el_modelo_elegido_corre_solo_en_el_rapido():
    import asyncio as aio
    from nova import cerebros
    vistos = []

    class C(cerebros.CerebroCadena):
        async def _abrir(self, modelo, mensajes, pensar, tools=None):
            vistos.append(modelo)
            raise cerebros.aiohttp.ClientPayloadError("x")
    c = C(None, "daniel", "", lambda *a, **k: None, modelo="alibaba-q38-flash")
    for cerebro in ("rapido", "largo"):
        try:
            aio.run(c._carrera([], "none", cerebro))
        except RuntimeError:
            pass
    assert vistos[0] == "alibaba-q38-flash" and sorted(vistos[1:]) == sorted(cerebros.MODELOS["largo"])


def test_frase_corta_va_pegada_a_la_siguiente():
    from nova import cerebros
    r = Stream(["", "Vale. ", "Lo dejo apuntado y te aviso cuando esté listo. ", "La reunión de mañana es a las diez y media. ", "Hecho."])
    async def trozos():
        return [f async for f in cerebros._por_frases(r, r.lineas[0])]
    assert asyncio.run(trozos()) == ["Vale. Lo dejo apuntado y te aviso cuando esté listo.",
                                     "La reunión de mañana es a las diez y media.", "Hecho."]
    assert r.closed


def test_transcribir_con_el_respaldo_de_mac_casa_sin_no_speech_prob():
    # el whisper de mac-casa (respaldo de stt-turbo) manda no_speech_prob: null; antes reventaba cada frase
    import numpy as np
    from nova import cerebros

    class R:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        async def json(self):
            return {"text": "¿Qué plazo pide?", "language": "es", "segments": [{"text": "¿Qué plazo pide?", "no_speech_prob": None}]}

    class H:
        def post(self, *a, **k):
            return R()
    c = cerebros.CerebroCadena(H(), "daniel", "Reunión con Nova.", lambda *a, **k: None)
    assert asyncio.run(c.transcribir(np.zeros(2400, np.float32))) == "¿Qué plazo pide?"

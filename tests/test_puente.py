"""El nivel de voz que mueve la boca del avatar (meet/puente.py), sin PulseAudio ni red."""
import importlib.util
import os
from array import array
from pathlib import Path

os.environ.setdefault("NOVA_WS", "ws://x")
_spec = importlib.util.spec_from_file_location("puente", Path(__file__).parent.parent / "meet" / "puente.py")
puente = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(puente)


def bloque(amplitud):
    return array("h", [amplitud if i % 2 else -amplitud for i in range(640)]).tobytes()


def test_silencio_es_boca_cerrada():
    assert puente.nivel(bloque(0)) == 0.0


def test_voz_normal_abre_a_medias_y_fuerte_satura():
    assert 0.2 < puente.nivel(bloque(2000)) < 0.6   # RMS ≈ 0,06 del fondo de escala
    assert puente.nivel(bloque(20000)) == 1.0


# INFRA-1277: la voz espera a la cara realista (y no más de ESPERA_CARA), y callar corta las dos.
import asyncio  # noqa: E402


class Reproductor:
    def __init__(self, loop):
        self.loop, self.escrito = loop, []
        self.stdin = self

    def write(self, pcm):
        self.escrito.append((pcm, self.loop.time()))


class Pagina:
    closed = False

    def __init__(self, loop):
        self.loop, self.fotos = loop, []

    async def send_bytes(self, b):
        self.fotos.append((b, self.loop.time()))

    async def send_str(self, s):
        pass


def montar():
    loop = asyncio.get_running_loop()
    p = puente.Puente()
    p.play, p.pagina = Reproductor(loop), Pagina(loop)

    async def al_motor(o):
        p.eventos.append(o)
    p.eventos, p.texto_al_motor = [], al_motor
    return p, asyncio.create_task(p.reproducir())


def test_sin_cara_la_voz_sale_al_momento():
    async def main():
        p, t = montar()
        p.frases.put_nowait((b"\0" * 9600, None))
        await asyncio.sleep(0.01)
        assert [x for x, _ in p.play.escrito] == [b"\0" * 9600]
        t.cancel()
    asyncio.run(main())


def test_con_cara_la_voz_espera_al_primer_fotograma_y_los_fotogramas_van_a_25_fps():
    async def main():
        p, t = montar()
        q = asyncio.Queue()
        p.frases.put_nowait((b"\0" * 9600, q))  # 0,1 s de voz
        await asyncio.sleep(0.05)
        assert p.play.escrito == []  # sin fotograma todavía, la voz no sale
        for f in (b"f0", b"f1", b"f2"):
            q.put_nowait(f)
        q.put_nowait(None)
        await asyncio.sleep(0.25)
        (_, t_voz), = p.play.escrito
        fotos = p.pagina.fotos
        assert [b for b, _ in fotos] == [b"f0", b"f1", b"f2"]
        assert abs(fotos[0][1] - (t_voz + puente.RETARDO_VOZ)) < 0.02  # la cara empieza cuando suena la voz
        assert abs(fotos[2][1] - fotos[0][1] - 2 * puente.FOTOGRAMA) < 0.02
        assert p.eventos[0]["modo"] == "ditto"
        t.cancel()
    asyncio.run(main())


def test_si_la_cara_no_llega_la_voz_sale_igual_tras_la_espera(monkeypatch):
    monkeypatch.setattr(puente, "ESPERA_CARA", 0.1)

    async def main():
        p, t = montar()
        q = asyncio.Queue()
        p.frases.put_nowait((b"\0" * 960, q))
        await asyncio.sleep(0.2)
        assert len(p.play.escrito) == 1 and p.eventos[0]["modo"] == "robot"
        q.put_nowait(b"tarde")  # el fotograma que llega tarde no se pinta
        await asyncio.sleep(0.05)
        assert p.pagina.fotos == []
        t.cancel()
    asyncio.run(main())


def test_callar_mientras_espera_su_cara_la_frase_no_suena():
    async def main():
        p, t = montar()
        q = asyncio.Queue()
        p.en_avatar.append(q)
        p.frases.put_nowait((b"\0" * 960, q))
        await asyncio.sleep(0.01)
        p.turno += 1  # lo que hace bajar() con «callar»
        p.cerrar_fotogramas()
        await asyncio.sleep(0.02)
        assert p.play.escrito == [] and p.pagina.fotos == []
        t.cancel()
    asyncio.run(main())


def test_conectar_reintenta_mientras_el_servicio_rechaza(monkeypatch):
    import aiohttp

    async def no_espera(_s):
        pass
    monkeypatch.setattr(puente.asyncio, "sleep", no_espera)

    class Http:
        intentos = 0

        async def ws_connect(self, url, **kw):
            Http.intentos += 1
            if Http.intentos < 3:  # los primeros segundos de vida del pod: connection refused
                raise aiohttp.ClientConnectorError(None, OSError(111, "refused"))
            return "ws"
    assert asyncio.run(puente.conectar(Http(), "ws://x")) == "ws" and Http.intentos == 3


def test_ajuste_enciende_la_cara_pedida_y_2d_la_vuelve_a_apagar(monkeypatch):
    monkeypatch.setattr(puente, "AVATAR", "ws://avatar:8790/ws")
    abiertas = []

    async def main():
        p, t = montar()
        p.http = "http"

        async def fake_avatar(_http):
            abiertas.append(p.cara_nombre)
            await asyncio.sleep(10)
        monkeypatch.setattr(p, "avatar", fake_avatar)
        p.ajustar("3d", "daniel")
        await asyncio.sleep(0.01)
        assert abiertas == ["daniel"] and not p.avatar_tarea.done()
        p.ajustar("3d", "leila")  # con la cara ya puesta, cambiar de cara reconecta (la foto vive en Ditto)
        await asyncio.sleep(0.02)
        assert abiertas == ["daniel", "leila"]
        p.ajustar("2d", None)  # la cara pedida se recuerda para cuando se vuelva a encender
        await asyncio.sleep(0.01)
        assert p.avatar_tarea.cancelled() and p.cara_nombre == "leila"
        monkeypatch.setattr(puente, "AVATAR", "")
        p.ajustar("3d", "leila")  # sin servicio de avatar no hay cara que encender
        await asyncio.sleep(0.01)
        assert abiertas == ["daniel", "leila"]
        t.cancel()
    asyncio.run(main())


def test_apagar_la_cara_devuelve_la_pagina_al_robot_aunque_este_abierta(monkeypatch):
    """`ajuste` a 2d cancela la tarea: es su `finally` el que limpia (CancelledError no lo atrapa un `except Exception`)."""
    import json

    import aiohttp

    class Cara:
        closed = False

        def __init__(self):
            self.pend = [(aiohttp.WSMsgType.BINARY, b"reposo", None)]  # el primero es la cara callada

        async def send_str(self, _s):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.pend:
                return aiohttp.WSMessage(*self.pend.pop(0))
            await asyncio.sleep(5)  # la reunión sigue: la cara no se cae sola
            raise StopAsyncIteration

    async def main():
        p, t = montar()
        p.pagina.mandados = []

        async def registrar(s):
            p.pagina.mandados.append(json.loads(s))
        p.pagina.send_str = registrar
        cara = Cara()

        async def conectar(_h, _u, **_kw):
            return cara
        monkeypatch.setattr(puente, "AVATAR", "ws://avatar:8790/ws")
        monkeypatch.setattr(puente, "conectar", conectar)
        p.http = "http"
        p.avatar_tarea = asyncio.create_task(p.avatar(p.http))
        await asyncio.sleep(0.02)
        assert p.cara is cara and p.reposo == b"reposo"
        p.ajustar("2d", None)
        await asyncio.sleep(0.05)
        assert p.avatar_tarea.cancelled()
        assert p.cara is None and p.reposo is None  # sin reposo: si se reenciende, trae su cara nueva
        assert p.eventos[-1]["evento"] == "avatar_fuera"
        assert {"cmd": "robot"} in p.pagina.mandados
        t.cancel()
    asyncio.run(main())


def test_arranque_en_2d_no_enciende_la_cara(monkeypatch):
    # El arranque del puente usa ajustar(): con avatar:"2d" la sesión empieza en robot (INFRA-1277)
    async def main():
        monkeypatch.setattr(puente, "AVATAR", "ws://avatar")
        p, t = montar()
        p.http = "http"
        p.avatar = lambda http: asyncio.sleep(30)
        p.ajustar(puente.MODO, None)  # sin NOVA_AVATAR_MODO: "2d"
        assert p.avatar_tarea is None
        p.ajustar("3d", None)
        assert p.avatar_tarea is not None
        p.avatar_tarea.cancel()
        t.cancel()
    asyncio.run(main())

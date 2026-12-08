"""El protocolo del servicio de avatar (avatar/servidor.py) con un Ditto de mentira: sin GPU ni proceso hijo."""
import asyncio
import importlib.util
import json
from pathlib import Path

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

_spec = importlib.util.spec_from_file_location("servidor", Path(__file__).parent.parent / "avatar" / "servidor.py")
servidor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(servidor)


class DittoFalso:
    """Como el proceso de Ditto: 3 fotogramas por frase, en orden; con parar, la frase se corta."""
    arranques = 0

    def __init__(self, cara):
        self.cara = cara  # el servicio la usa para saber si hay que recargar (INFRA-1320)
        self.mensajes = asyncio.Queue()
        self.parar = asyncio.Event()
        self.entrada = self

    async def arrancar(self):
        DittoFalso.arranques += 1
        return ("listo", 1.0, b"reposo")

    def put(self, pcm):
        asyncio.get_running_loop().create_task(self._frase(pcm))

    async def _frase(self, pcm):
        self.parar.clear()
        n = 0
        for i in range(3):
            await asyncio.sleep(0.02)
            if self.parar.is_set():
                break
            n += 1
            self.mensajes.put_nowait(("jpg", pcm[:1] + bytes([i])))
        self.mensajes.put_nowait(("fin", n))

    def vivo(self):
        return True

    def cerrar(self):
        pass


async def leer_hasta(ws, evento):
    """Fotogramas (bytes) hasta el evento de texto `evento`."""
    out = []
    while True:
        m = await asyncio.wait_for(ws.receive(), 2)
        if m.type == WSMsgType.BINARY:
            out.append(m.data)
        elif json.loads(m.data)["evento"] == evento:
            return out


def correr(prueba):
    async def main():
        async with TestClient(TestServer(servidor.app(servidor.Servicio(DittoFalso)))) as c:
            await prueba(c)
    asyncio.run(main())


def test_frases_en_orden_con_sus_fotogramas_y_reposo_al_empezar():
    async def prueba(c):
        ws = await c.ws_connect("/ws")
        await ws.send_str(json.dumps({"evento": "hola"}))
        assert json.loads((await ws.receive()).data)["evento"] == "listo"
        assert (await ws.receive()).data == b"reposo"
        await ws.send_bytes(b"A")
        await ws.send_bytes(b"B")
        assert await leer_hasta(ws, "fin_frase") == [b"A\x00", b"A\x01", b"A\x02"]
        assert await leer_hasta(ws, "fin_frase") == [b"B\x00", b"B\x01", b"B\x02"]
    correr(prueba)


def test_una_reunion_a_la_vez_la_segunda_recibe_4403():
    async def prueba(c):
        primera = await c.ws_connect("/ws")
        await primera.send_str(json.dumps({"evento": "hola"}))
        await primera.receive()
        segunda = await c.ws_connect("/ws")
        m = await segunda.receive()
        assert m.type == WSMsgType.CLOSE and m.data == 4403
        await primera.close()
        await asyncio.sleep(0.05)
        tercera = await c.ws_connect("/ws")  # libre otra vez al irse la primera
        await tercera.send_str(json.dumps({"evento": "hola"}))
        assert json.loads((await tercera.receive()).data)["evento"] == "listo"
    correr(prueba)


def test_callar_corta_la_frase_y_tira_las_pendientes():
    async def prueba(c):
        ws = await c.ws_connect("/ws")
        await ws.send_str(json.dumps({"evento": "hola"}))
        await ws.receive(), await ws.receive()
        await ws.send_bytes(b"A")
        await ws.send_bytes(b"B")  # en cola: callar la tira
        await asyncio.sleep(0.01)
        await ws.send_str(json.dumps({"cmd": "callar"}))
        await leer_hasta(ws, "callado")
        await ws.send_bytes(b"C")
        assert await leer_hasta(ws, "fin_frase") == [b"C\x00", b"C\x01", b"C\x02"]  # ni rastro de A ni de B
        await ws.send_str(json.dumps({"cmd": "callar"}))  # sin nada en curso: callado al momento
        assert await leer_hasta(ws, "callado") == []
    correr(prueba)


def test_la_frase_cortada_por_una_sesion_que_se_va_no_llega_a_la_siguiente():
    async def prueba(c):
        ws = await c.ws_connect("/ws")
        await ws.send_str(json.dumps({"evento": "hola"}))
        await ws.receive(), await ws.receive()
        await ws.send_bytes(b"A")
        await asyncio.sleep(0.005)
        await ws.close()
        ws = await c.ws_connect("/ws")
        await ws.send_str(json.dumps({"evento": "hola"}))
        await ws.receive(), await ws.receive()
        await ws.send_bytes(b"B")
        assert await leer_hasta(ws, "fin_frase") == [b"B\x00", b"B\x01", b"B\x02"]
        assert DittoFalso.arranques >= 1
    correr(prueba)


def test_la_cara_pedida_es_la_del_servicio_si_no_esta(tmp_path, monkeypatch):
    (tmp_path / "daniel.png").write_bytes(b"x")
    monkeypatch.setattr(servidor, "CARA", str(tmp_path / "leila.png"))
    monkeypatch.setattr(servidor, "CARAS", str(tmp_path))
    assert servidor._ruta("daniel") == str(tmp_path / "daniel.png")
    for mala in ("nadie", "../../etc/passwd", ""):  # sin png no se cae la reunión: sirve la suya
        assert servidor._ruta(mala) == str(tmp_path / "leila.png"), mala

    async def main():
        async with TestClient(TestServer(servidor.app(servidor.Servicio(DittoFalso)))) as c:
            ws = await c.ws_connect("/ws")
            await ws.send_str(json.dumps({"evento": "hola", "cara": "daniel"}))
            assert json.loads((await ws.receive()).data)["cara"] == "daniel"
    asyncio.run(main())

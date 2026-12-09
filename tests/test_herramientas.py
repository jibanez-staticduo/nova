"""INFRA-1245: tool calls a trozos, el bucle del cerebro largo y la caja de herramientas (lista blanca, perfil)."""
import asyncio
import json
from types import SimpleNamespace

from nova import cerebros, herramientas
from nova.cerebros import CerebroCadena
from nova.herramientas import Caja


def linea(delta):
    return b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode()


class Resp:
    status = 200

    def __init__(self, lineas):
        self.lineas, self.closed = lineas, False

    @property
    def content(self):
        async def gen():
            for l in self.lineas:
                yield l
        return gen()

    def close(self):
        self.closed = True


class Http:
    def __init__(self, lineas):
        self.lineas, self.bodies = lineas, []

    async def post(self, url, json=None, headers=None):
        self.bodies.append(json)
        return Resp(self.lineas)


def test_abrir_junta_los_trozos_de_tool_calls_como_los_manda_alibaba():
    trozos = [linea({"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "jira_get_issue", "arguments": ""}}]}),
              linea({"tool_calls": [{"index": 0, "id": "", "function": {"arguments": "{\"issue_key\": \"INF"}}]}),
              linea({"tool_calls": [{"index": 0, "id": "", "function": {"arguments": "RA-1219\"}"}}]}),
              b"data: [DONE]"]
    http = Http(trozos)
    c = CerebroCadena(http, "daniel", "", lambda *a, **k: None)
    r, llamadas = asyncio.run(c._abrir("m", [], "low", [{"type": "function"}]))
    assert r is None and http.bodies[0]["tools"]
    assert llamadas == [{"id": "call_1", "type": "function",
                         "function": {"name": "jira_get_issue", "arguments": "{\"issue_key\": \"INFRA-1219\"}"}}]


def test_abrir_sin_tools_no_las_manda_y_devuelve_el_texto():
    http = Http([linea({"content": "Hola."})])
    r, primera = asyncio.run(CerebroCadena(http, "daniel", "", lambda *a, **k: None)._abrir("m", [], "low"))
    assert r is not None and b"Hola." in primera and "tools" not in http.bodies[0]


class CajaFalsa:
    def __init__(self):
        self.llamadas = []

    async def tools(self):
        return [{"type": "function", "function": {"name": "jira_get_issue"}}]

    async def llamar(self, nombre, args):
        self.llamadas.append((nombre, args))
        return "INFRA-1219: In Progress"


def test_largo_usa_la_herramienta_y_contesta_con_su_resultado():
    caja = CajaFalsa()
    c = CerebroCadena(None, "daniel", "", lambda *a, **k: None, caja=caja)
    vistos = []
    pedir = [{"id": "c1", "type": "function", "function": {"name": "jira_get_issue", "arguments": "{\"issue_key\": \"INFRA-1219\"}"}}]

    async def carrera(mensajes, pensar, nombre, tools=None, espera=0):
        vistos.append((mensajes, tools))
        if len(vistos) == 1:
            return None, pedir
        return "stream", linea({"content": "Está en curso."})
    c._carrera = carrera
    r, primera = asyncio.run(c._largo([{"role": "system", "content": "s"}, {"role": "user", "content": "¿INFRA-1219?"}]))
    assert r == "stream" and caja.llamadas == [("jira_get_issue", {"issue_key": "INFRA-1219"})]
    segunda = vistos[1][0]
    assert segunda[-2] == {"role": "assistant", "content": None, "tool_calls": pedir}
    assert segunda[-1] == {"role": "tool", "tool_call_id": "c1", "content": "INFRA-1219: In Progress"}


def test_el_largo_tiene_mas_presupuesto_que_el_rapido():
    """Medido 11-11: con el residente cargado (10,9 s el primer token) los 15 s cortaban al largo antes de poder
    hablar. A él se le escucha solo tras la coletilla del rápido, así que no hay primer token que proteger."""
    c = CerebroCadena(None, "daniel", "", lambda *a, **k: None, caja=CajaFalsa())
    pedir = [{"id": "c1", "type": "function", "function": {"name": "jira_get_issue", "arguments": "{}"}}]
    esperas = []

    async def carrera(mensajes, pensar, nombre, tools=None, espera=cerebros.ESPERA_S):
        esperas.append(espera)
        return (None, pedir) if len(esperas) == 1 else ("stream", linea({"content": "In Progress"}))
    c._carrera = carrera
    asyncio.run(c._largo([{"role": "system", "content": "s"}, {"role": "user", "content": "¿INFRA-1219?"}]))
    assert esperas == [cerebros.ESPERA_TRAS_S, cerebros.ESPERA_TRAS_S]  # también la que decide llamar a la herramienta
    assert cerebros.ESPERA_TRAS_S > cerebros.ESPERA_S  # el rápido sigue con los 15 s: ese sí protege el primer token


def test_rapido_pasa_la_consulta_al_largo_solo_con_herramientas():
    vistos = {}

    async def correr(caja):
        c = CerebroCadena(None, "daniel", "", lambda *a, **k: None, caja=caja)

        async def carrera(mensajes, pensar, nombre, tools=None, espera=0):
            vistos[(caja is not None, nombre)] = mensajes[0]["content"]
            return Resp([]), linea({"content": "Vale."})
        c._carrera = carrera
        return [f async for f in c.frases([{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])]
    asyncio.run(correr(CajaFalsa()))
    asyncio.run(correr(None))
    assert "consultar la memoria" in vistos[(True, "rapido")]
    assert "consultar la memoria" not in vistos[(False, "rapido")]


def test_caja_solo_anuncia_lecturas_de_la_lista_y_omite_fuentes_sin_secreto(monkeypatch):
    monkeypatch.setenv("NOVA_SECRETO_NOVA_ATLASSIAN", "x")
    monkeypatch.delenv("NOVA_SECRETO_NOVA_HINDSIGHT_TIENDA", raising=False)
    monkeypatch.delenv("NOVA_SECRETO_NOVA_HINDSIGHT_CLAUDE_PERSONAL", raising=False)
    llamadas = []

    async def mcp(http, fuente, metodo, *args):
        if metodo == "list_tools":
            return SimpleNamespace(tools=[SimpleNamespace(name=n, description="d", inputSchema={"type": "object"})
                                          for n in ("jira_get_issue", "jira_create_issue", "jira_search")])
        llamadas.append((fuente.ruta, args))
        return SimpleNamespace(content=[SimpleNamespace(text="ok")])
    monkeypatch.setattr(herramientas, "_mcp", mcp)
    eventos = []

    async def main():
        caja = Caja(None, "skirmshop", lambda k, **kw: eventos.append((k, kw)))
        nombres = [t["function"]["name"] for t in await caja.tools()]
        return nombres, await caja.llamar("jira_get_issue", {"issue_key": "INFRA-1"}), \
            await caja.llamar("jira_create_issue", {})
    nombres, ok, no = asyncio.run(main())
    assert sorted(nombres) == ["buscar_web", "jira_get_issue", "jira_search"]  # nunca la escritura
    assert ok == "ok" and no.startswith("herramienta desconocida") and llamadas == [("/atlassian", ("jira_get_issue", {"issue_key": "INFRA-1"}))]
    assert ("herramientas_sin_secreto", {"fuentes": ["hindsight-claude-personal", "hindsight-tienda"]}) in eventos


def test_perfiles_solo_nombran_fuentes_que_existen():
    for fuentes in herramientas.PERFILES.values():
        assert all(f == "web" or f in herramientas.FUENTES for f in fuentes)


def test_c1_con_banco_nada_sale_del_cluster():
    """Veredicto de security INFRA-1248, C1: con caja (perfil con banco), ningún POST a un modelo fuera del clúster,
    ni en el rápido ni en el largo; sin caja, la carrera sigue como estaba."""
    from nova.cerebros import LOCAL

    async def correr(caja):
        abiertos = []
        c = CerebroCadena(None, "daniel", "", lambda *a, **k: None, caja=caja)

        async def abrir(modelo, mensajes, pensar, tools=None):
            abiertos.append(modelo)
            return Resp([]), linea({"content": "Vale."})
        c._abrir = abrir
        [f async for f in c.frases([{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])]
        return set(abiertos)
    assert asyncio.run(correr(CajaFalsa())) == {LOCAL}
    assert len(asyncio.run(correr(None))) > 1


def test_si_el_rapido_no_contesta_habla_el_largo():
    """Con caja solo corre el residente (C1): si su cola deja al rápido sin texto, el turno no muere; contesta el largo."""
    c = CerebroCadena(None, "daniel", "", lambda *a, **k: None, caja=CajaFalsa())

    async def carrera(mensajes, pensar, nombre, tools=None, espera=0):
        if nombre == "rapido":
            raise RuntimeError("ni el residente ni Alibaba contestan (rapido)")
        return Resp([]), linea({"content": "Ocho patas."})
    c._carrera = carrera

    async def todo():
        return [f async for f in c.frases([{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])]
    assert asyncio.run(todo()) == ["Ocho patas."]

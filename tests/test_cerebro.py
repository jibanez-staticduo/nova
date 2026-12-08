"""El pod del cerebro y su guard (INFRA-1382 C6/C7): la topología firmada por security, la lista blanca de env,
el token de la sesión en el guard y el gate hablado antes de cualquier escritura."""
import asyncio
import json
import os

import aiohttp
import yaml
from aiohttp.test_utils import TestClient, TestServer

from nova import app as nova
from nova import cli, guardia, kube, motor

# Lo que la key nova de LiteLLM acepta por /v1/messages (medido 15-11); el pod no ve nada más.
ENV_PERMITIDO = {"NOVA_TOKEN", "NOVA_GUARDIA_URL", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"}


def test_el_pod_del_cerebro_es_la_topologia_de_security(monkeypatch):
    monkeypatch.setattr(kube, "CEREBRO_IMAGEN", "registry.local/homelab/nova-cerebro:v0.1.36")
    p = kube.pod_cerebro("abc123", "http://nova.nova.svc.cluster.local:3030", "abc123", 3600)
    c, spec = p["spec"]["containers"][0], p["spec"]
    assert p["metadata"]["name"] == "nova-cerebro-abc123"
    assert c["image"] == kube.CEREBRO_IMAGEN != ""
    assert {e["name"] for e in c["env"]} == ENV_PERMITIDO  # ni NOVA_SECRETO_*, ni la url del gateway, ni SA
    assert not any(e["name"].startswith("NOVA_SECRETO") for e in c["env"])
    assert spec["automountServiceAccountToken"] is False and spec["priorityClassName"] == "preemptible"
    assert spec["activeDeadlineSeconds"] == 3720
    assert spec["securityContext"] == {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000,
                                       "seccompProfile": {"type": "RuntimeDefault"}}
    sc = c["securityContext"]
    assert sc["allowPrivilegeEscalation"] is False and sc["readOnlyRootFilesystem"] is True
    assert sc["capabilities"] == {"drop": ["ALL"]}
    assert c["resources"] == {"requests": {"cpu": "100m", "memory": "384Mi"}, "limits": {"memory": "1Gi"}}
    # todo lo que el CLI escribe va a un emptyDir: no hay PVC que proteger (security, INFRA-1386)
    assert [v["name"] for v in spec["volumes"]] == ["tmp"] and "persistentVolumeClaim" not in json.dumps(spec)
    assert c["volumeMounts"] == [{"name": "tmp", "mountPath": "/tmp"}]
    assert next(e for e in c["env"] if e["name"] == "CLAUDE_CONFIG_DIR")["value"].startswith("/tmp/")  # lo honra cerebrod


def test_la_red_del_cerebro_solo_habla_con_el_motor():
    doc = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..", "k8s", "base", "network-cerebro.yaml")))
    assert doc["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == "nova-cerebro"
    assert doc["spec"]["policyTypes"] == ["Ingress", "Egress"]
    ing, egr = doc["spec"]["ingress"], doc["spec"]["egress"]
    assert len(ing) == 1 and ing[0]["from"] == [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "nova"}}}]
    assert ing[0]["ports"] == [{"port": kube.CEREBRO_PUERTO, "protocol": "TCP"}]
    # dos salidas y ninguna más: el motor (el guard y el relay) y el DNS para resolver su nombre. El gateway de las
    # fuentes no está en la lista, y eso es lo que hace inviolable el gate: aunque el CLI quisiera escribir por su
    # cuenta, no tiene ruta — y las credenciales tampoco están en el pod.
    assert [(r["to"], r["ports"]) for r in egr] == [
        ([{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "nova"}}}],
         [{"port": guardia.PUERTO, "protocol": "TCP"}]),
        ([{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}],
         [{"port": 53, "protocol": "UDP"}])]
    assert "agentgateway" not in json.dumps(doc).lower()


def _apunta(creados, pod):
    async def coro():
        creados.append(pod["metadata"]["name"])
    return coro()


def correr(prueba):
    async def main():
        nova.sesiones.clear()
        async with TestClient(TestServer(nova.app())) as c:
            await prueba(c)
    asyncio.run(main())


def test_modo_agente_crea_los_dos_pods_y_los_borra_al_salir(monkeypatch):
    creados = []
    monkeypatch.setattr(nova, "MODO_AGENTE", True)
    monkeypatch.setattr(nova, "CLI_IMAGEN", "harbor/nova-cerebro:1")
    monkeypatch.setattr(kube, "crear", lambda pod: _apunta(creados, pod))
    monkeypatch.setattr(kube, "borrar",
                        lambda nombre, *_a: _apunta(creados, {"metadata": {"name": nombre}, "borrado": True}))

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "modo": "agente", "herramientas": "personal"})
        assert r.status == 201, await r.text()
        sid = (await r.json())["id"]
        assert creados == [f"nova-meet-{sid}", f"nova-cerebro-{sid}", f"nova-cerebro-{sid}"]
        assert nova.sesiones[sid]["cerebro_url"] == f"http://nova-cerebro-{sid}.nova.svc.cluster.local:8090/pensar"
        assert nova.sesiones[sid]["caja"] is not None  # el guard la necesita desde el primer tools/list del pod
        nova.sesiones[sid]["cerebro"] = object()  # lo que `correr` pone: el nombre del pod no puede chocar con él
        r = await c.delete(f"/sesiones/{sid}")
        assert r.status == 200
        assert f"nova-cerebro-{sid}" in creados
    correr(prueba)


def test_sin_imagen_no_hay_modo_agente(monkeypatch):
    monkeypatch.setattr(nova, "MODO_AGENTE", True)
    monkeypatch.setattr(nova, "CLI_IMAGEN", "")

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "modo": "agente"})
        assert r.status == 409
    correr(prueba)


def test_el_guard_exige_el_token_de_la_sesion():
    """Sin el id de la sesión como bearer no hay guard: fail-closed (C6)."""
    async def prueba(c, s, caja):
        assert (await rpc(c, "tools/list", sid="noexiste")).status == 401
        assert (await rpc(c, "tools/list", token="otro")).status == 401
        assert (await rpc(c, "tools/call", {"name": "jira_add_comment", "arguments": {}}, token="otro")).status == 401
        s.fin = nova.sesiones["s1"]["fin"] = "delete"  # terminada: ya no hay guard aunque el pod tarde en morir
        assert (await rpc(c, "tools/list")).status == 401
    guard(prueba)


class CajaFalsa:
    """Lo que el guard necesita de una caja: sus esquemas y llamar()."""

    def __init__(self):
        self.llamadas = []
        self.esquemas = [{"type": "function", "function": {"name": "buscar_web", "description": "busca",
                                                           "parameters": {"type": "object"}}},
                         {"type": "function", "function": {"name": "jira_add_comment", "description": "comenta",
                                                          "parameters": {"type": "object"}}}]

    async def tools(self):
        return self.esquemas

    async def llamar(self, nombre, args):
        self.llamadas.append((nombre, args))
        return f"hecho {nombre}"


def guard(prueba, confirmar=None):
    """El guard solo, con una sesión montada a mano."""
    async def main():
        s = motor.Sesion(id="s1")
        s.confirmar = confirmar or (lambda *a, **kw: asyncio.sleep(0, result="no"))
        caja = CajaFalsa()
        nova.sesiones["s1"] = {"sesion": s, "caja": caja, "modo": "agente"}
        async with TestClient(TestServer(guardia.app(nova.sesiones))) as c:
            await prueba(c, s, caja)
        nova.sesiones.clear()
    asyncio.run(main())


def rpc(c, metodo, params=None, sid="s1", token="s1"):
    return c.post(f"/cerebro/{sid}/mcp", headers={"Authorization": f"Bearer {token}"},
                  json={"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params or {}})


def test_el_guard_da_las_herramientas_de_la_sesion_y_nadie_mas():
    async def prueba(c, s, caja):
        r = await rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "claude", "version": "1"}})
        assert r.status == 200 and (await r.json())["result"]["serverInfo"]["name"] == "nova-guardia"
        r = await rpc(c, "tools/list")
        nombres = sorted(t["name"] for t in (await r.json())["result"]["tools"])
        assert nombres == ["buscar_web", "jira_add_comment"]
        r = await rpc(c, "tools/call", {"name": "buscar_web", "arguments": {"consulta": "x"}})
        assert (await r.json())["result"]["content"][0]["text"] == "hecho buscar_web"
        assert caja.llamadas == [("buscar_web", {"consulta": "x"})]
        r = await rpc(c, "tools/call", {"name": "no_existe", "arguments": {}})
        assert r.status == 200 and (await r.json())["result"]["isError"] is True
    guard(prueba)


def test_escribir_sin_el_si_no_sale_del_motor():
    """El gate (C7): el guard pregunta antes de reenviar una escritura; sin «sí» no hay llamada ni al gateway."""
    async def prueba(c, s, caja):
        r = await rpc(c, "tools/call", {"name": "jira_add_comment", "arguments": {"issue": "INFRA-1", "texto": "h"}})
        assert (await r.json())["result"]["isError"] is True
        assert caja.llamadas == []
        assert [e["evento"] for e in s.eventos][-1] == "escritura_bloqueada"
    guard(prueba)


def test_con_el_si_la_escritura_pasa_y_queda_auditada():
    async def prueba(c, s, caja):
        r = await rpc(c, "tools/call", {"name": "jira_add_comment", "arguments": {"issue": "INFRA-1", "texto": "h"}})
        assert (await r.json())["result"]["content"][0]["text"] == "hecho jira_add_comment"
        assert caja.llamadas == [("jira_add_comment", {"issue": "INFRA-1", "texto": "h"})]
        piden = [e for e in s.eventos if e["evento"] == "escritura_pide"]
        assert piden and "jira_add_comment" in piden[0]["resumen"] and "INFRA-1" in piden[0]["resumen"]
    guard(prueba, confirmar=lambda *a, **kw: asyncio.sleep(0, result="si"))


def test_el_daemon_del_pod_devuelve_frases_y_eventos(monkeypatch, tmp_path):
    """`cerebrod` con el CLI de mentira: /pensar → frases, los eventos del CLI vuelven y la lista la da el guard."""
    from aiohttp import web
    from nova import cerebrod

    async def main():
        s = motor.Sesion(id="s1")
        caja = CajaFalsa()
        sesiones = {"s1": {"sesion": s, "caja": caja, "modo": "agente"}}
        monkeypatch.setattr(cerebrod, "TOKEN", "s1")
        monkeypatch.setattr(cerebrod, "GUARDIA_URL", "http://127.0.0.1:3031/cerebro/s1/mcp")
        # el pod lo recibe de kube.pod_cerebro; el test lo pone él: sin esto el daemon depende del entorno de quien llama
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:3031")
        monkeypatch.setattr(cli, "CLI", ["python3", os.path.join(os.path.dirname(__file__), "cli_falsa.py")])
        monkeypatch.setattr(cli, "CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("NOVA_CLI_GUION", str(tmp_path / "g.json"))
        (tmp_path / "g.json").write_text(json.dumps([
            {"type": "stream_event", "event": {"type": "content_block_delta",
                                               "delta": {"type": "text_delta", "text": "Comento INFRA-1."}}},
            {"type": "result", "is_error": False, "num_turns": 1}]), encoding="utf-8")
        runners = []
        for a, puerto in ((guardia.app(sesiones), 3031), (cerebrod.app(), 3032)):
            r = web.AppRunner(a)
            await r.setup()
            await web.TCPSite(r, "127.0.0.1", puerto).start()
            runners.append(r)
        frases, eventos = [], []
        async with aiohttp.ClientSession() as http:
            async with http.post("http://127.0.0.1:3032/pensar",
                                 headers={"Authorization": "Bearer s1"},
                                 json={"mensajes": [{"role": "system", "content": "Eres Nova."},
                                                    {"role": "user", "content": "Comenta el ticket."}]}) as resp:
                assert resp.status == 200
                async for linea in resp.content:
                    d = json.loads(linea)
                    (frases if "frase" in d else eventos).append(d.get("frase") or d["evento"])
            assert (await http.post("http://127.0.0.1:3032/pensar", json={"mensajes": []})).status == 401
        await asyncio.gather(*(r.cleanup() for r in runners))
        assert frases == ["Comento INFRA-1."]
        assert "cli_turno" in eventos  # lo que pasó dentro del CLI llega al motor
    asyncio.run(main())


def test_cerebro_remoto_reintenta_una_vez_y_cuenta_eventos():
    """La punta del motor: con el pod todavía levantando (conexión rechazada) se reintenta y el turno sale."""
    from aiohttp import web

    recibido, eventos, listo = [], [], asyncio.Event()

    async def pensar(req):
        recibido.append((await req.json())["mensajes"])
        out = web.StreamResponse()
        await out.prepare(req)
        for d in ({"frase": "Hola."}, {"evento": "cli_turno", "vueltas": 0, "s": 1.0}):
            await out.write(json.dumps(d).encode() + b"\n")
        await out.write_eof()
        return out

    async def main():
        a = web.Application()
        a.router.add_post("/pensar", pensar)
        r = web.AppRunner(a)
        await r.setup()
        asyncio.create_task(espera(listo, r))  # el pod se levanta después del primer intento fallido
        async with aiohttp.ClientSession() as http:
            punta = cli.CerebroRemoto(http, "daniel", "", apunta, url="http://127.0.0.1:3033/pensar", token="s1")
            salida = [f async for f in punta._largo_texto([{"role": "system", "content": "Eres Nova."},
                                                           {"role": "user", "content": "hola"}])]
        await r.cleanup()
        assert salida == ["Hola."]
        assert [e[0] for e in eventos] == ["cerebro_reintenta", "cli_turno"]
        assert len(recibido) == 1 and recibido[0][1]["content"] == "hola"

    def apunta(k, **kw):
        eventos.append((k, kw))
        if k == "cerebro_reintenta":
            listo.set()

    async def espera(e, runner):
        await e.wait()
        await web.TCPSite(runner, "127.0.0.1", 3033).start()
    asyncio.run(main())

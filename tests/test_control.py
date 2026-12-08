"""Guardarraíles de llamada del control: lista permitida, una a la vez, teléfono conectado, tope diario, token."""
import asyncio
import json
import os
import types

import yaml
from aiohttp.test_utils import TestClient, TestServer

from nova import app as nova
from nova.contrato import ENTRA, SALE


def correr(prueba):
    async def main():
        nova.sesiones.clear()
        nova.telefono["ws"] = None
        nova.gasto.update(dia="", s=0.0)
        async with TestClient(TestServer(nova.app())) as c:
            await prueba(c)
    asyncio.run(main())


def test_llamada_solo_a_la_lista_una_a_la_vez_y_con_telefono(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34699999999"})
        assert r.status == 403
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001"})
        assert r.status == 503  # el adaptador del x86 no está conectado
        r = await c.get("/ws/telefono")
        assert r.status == 401  # sin token no hay canal de teléfono
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001"})
        assert r.status == 201
        sid = (await r.json())["id"]
        orden = json.loads((await tel.receive()).data)
        assert orden == {"cmd": "llamar", "sesion": sid, "numero": "+34600000001"}
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001"})
        assert r.status == 409
        await tel.close()
    correr(prueba)


def test_tope_diario(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")
    monkeypatch.setattr(nova, "MINUTOS_DIA", 1)

    async def prueba(c):
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        nova.gastado_hoy()
        nova.gasto["s"] = 61
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001"})
        assert r.status == 429
        await tel.close()
    correr(prueba)


def test_reunion_exige_url_de_meet_y_nombre_limpio():
    async def prueba(c):
        for destino in ("https://evil.example/x", "https://meet.google.com/linkredirect?dest=https://evil"):
            r = await c.post("/sesiones", json={"tipo": "reunion", "destino": destino})
            assert r.status == 400, destino
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "nombre": "Nova&ws=wss://evil.example"})
        assert r.status == 400
    correr(prueba)


def test_cuenta_elije_el_perfil_de_google(monkeypatch):
    creados = []

    async def crear(pod):
        creados.append(pod)
    monkeypatch.setattr(nova.kube, "crear", crear)
    env_de = lambda pod: {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    claim = lambda pod: pod["spec"]["volumes"][-1]["persistentVolumeClaim"]["claimName"]

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "cuenta": "cuenta-secundaria@example.com"})
        assert r.status == 201
        assert env_de(creados[0])["PERFIL"] == "/perfil/cuentas/cuenta-secundaria@example.com"
        # dos Novas a la vez: un volumen cifrado por cuenta (LUKS se abre una sola vez) y la misma cuenta no se repite
        assert claim(creados[0]) == "nova-perfil-demo"
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "cuenta": "cuenta-secundaria@example.com"})
        assert r.status == 409
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij"})
        assert r.status == 201 and claim(creados[1]) == "nova-perfil"
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "cuenta": "otra@example.com"})
        assert r.status == 400
        assert (await c.post("/perfil/login", json={"cuenta": "otra@example.com"})).status == 422
        r = await c.post("/perfil/login", json={"cuenta": "cuenta-secundaria@example.com"})
        assert r.status == 201 and (await r.json())["cuenta"] == "cuenta-secundaria@example.com"
        assert env_de(creados[2]) == {"MODO": "login", "PERFIL": "/perfil/cuentas/cuenta-secundaria@example.com"}
        assert claim(creados[2]) == "nova-perfil-demo"
    correr(prueba)


def test_el_volumen_de_cada_cuenta_esta_en_el_gitops():
    """El nombre del PVC lo calcula `kube.pvc_de`: si el manifest no lo trae, el pod no arranca (medido el 17-11), y
    `longhorn-encrypted` exige un Secret con el mismo nombre que el PVC para abrir el LUKS (medido el 18-11)."""
    docs = [d for d in yaml.safe_load_all(open(os.path.join(os.path.dirname(__file__), "..", "k8s", "base",
                                                             "manifest.yaml"))) if d]
    nombres = lambda kind: {d["metadata"]["name"] for d in docs if d.get("kind") == kind}
    for pvc in {nova.kube.pvc_de(c) for c in nova.kube.CUENTAS}:
        assert pvc in nombres("PersistentVolumeClaim") and pvc in nombres("ExternalSecret"), pvc


def test_lista_de_sesiones_devuelve_la_forma_exacta(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")

    async def prueba(c):
        assert await (await c.get("/sesiones")).json() == []
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001", "ttl_s": 60})
        assert r.status == 201
        sid = (await r.json())["id"]
        await tel.receive()  # la orden de marcar sale igual: la lista no la cambia
        esperada = {"id": sid, "tipo": "llamada", "destino": "+34600000001", "persona": "nova",
                    "voz": "daniel", "idioma": "es", "modelo": "", "modo": "lectura", "ruta": "", "objetivo": "",
                    "avatar": "2d", "cara": "leila", "cuenta": "cuenta-nova@example.com", "ttl_s": 60}
        r = await c.get("/sesiones")
        assert r.status == 200
        assert await r.json() == [dict(esperada, fin=None)]  # sin eventos: eso es /estado
        await c.delete(f"/sesiones/{sid}")
        assert await (await c.get("/sesiones")).json() == [dict(esperada, fin="delete")]  # terminada, sin purgar
        await tel.close()
    correr(prueba)


def test_probador_y_guion_sin_la_variable_dan_400(monkeypatch):
    monkeypatch.setattr(nova, "PROBADOR_PERMITIDO", False)  # como en producción

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "persona": "probador"})
        assert r.status == 400 and "NOVA_PROBADOR" in await r.text()
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "guion": [[5, "hola"]], "persona": "nova"})
        assert r.status == 400
    correr(prueba)


def test_probador_y_guion_con_la_variable_se_aceptan(monkeypatch):
    monkeypatch.setattr(nova, "PROBADOR_PERMITIDO", True)  # como pide scripts/smoke.py

    async def sin_pod(*_a):
        return None

    monkeypatch.setattr(nova.kube, "crear", sin_pod)

    async def prueba(c):
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "persona": "probador", "guion": [[5, "hola"]], "ttl_s": 60})
        assert r.status == 201
        assert [x["persona"] for x in await (await c.get("/sesiones")).json()] == ["probador"]
    correr(prueba)


def test_persona_viene_de_los_perfiles(configmaps):
    async def prueba(c):
        configmaps["nova-perfiles"]["data"]["rota.yaml"] = "nombre: Rota\nsoul: x\npresentacion: {es: Hola.}\n"
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "persona": "nadie"})
        assert r.status == 400 and "rota" in await r.text()
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij",
                                            "persona": "rota"})
        assert r.status == 400 and "inteligencia artificial" in await r.text()
    correr(prueba)


def test_api_de_perfiles():
    lia = {"nombre": "Lía", "soul": "Eres Lía.", "presentacion": {"es": "Hola, soy Lía, una IA."}}

    async def prueba(c):
        r = await c.put("/perfiles/recepcion", json=lia)
        assert r.status == 200 and (await r.json())["voz"] == "daniel"
        r = await c.put("/perfiles/recepcion", json={**lia, "presentacion": {"es": "Hola, soy Lía."}})
        assert r.status == 422 and "AI Act" in (await r.json())["error"]
        assert (await c.put("/perfiles/Mal_Nombre", json=lia)).status == 422
        assert (await c.put("/perfiles/x", data="no json")).status == 422
        nombres = {p["perfil"]: p.get("nombre") for p in (await (await c.get("/perfiles")).json())["perfiles"]}
        assert nombres["recepcion"] == "Lía" and nombres["nova"] == "Nova"
        assert (await c.delete("/perfiles/nova")).status == 409
        assert (await c.delete("/perfiles/recepcion")).status == 200
        assert (await c.delete("/perfiles/recepcion")).status == 404
    correr(prueba)


def test_modelo_elegible_por_sesion(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")

    async def prueba(c):
        llamada = {"tipo": "llamada", "destino": "+34600000001", "ttl_s": 60}
        r = await c.post("/sesiones", json=dict(llamada, modelo="gpt-6-luna"))
        assert r.status == 400 and "anthropic-haiku-5-5" in await r.text()
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        r = await c.post("/sesiones", json=dict(llamada, modelo="alibaba-q38-flash"))
        assert r.status == 201
        await tel.receive()
        assert (await (await c.get("/sesiones")).json())[0]["modelo"] == "alibaba-q38-flash"
        await tel.close()
    correr(prueba)


def test_perfil_con_modelo_desconocido_no_vale():
    import pytest
    from nova import perfiles
    base = {"nombre": "Nova", "soul": "Eres Nova.", "presentacion": {"es": "Hola, soy Nova, una inteligencia artificial."}}
    assert perfiles.validar(dict(base, modelo="anthropic-haiku-5-5")).modelo == "anthropic-haiku-5-5"
    with pytest.raises(ValueError, match="modelo"):
        perfiles.validar(dict(base, modelo="gpt-6-luna"))


def test_objetivo_va_a_la_sesion_y_tiene_tope(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")

    async def prueba(c):
        llamada = {"tipo": "llamada", "destino": "+34600000001", "ttl_s": 60}
        r = await c.post("/sesiones", json=dict(llamada, objetivo="x" * (nova.OBJETIVO_MAX + 1)))
        assert r.status == 400 and "objetivo" in await r.text()
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        r = await c.post("/sesiones", json=dict(llamada, objetivo="  Cerrar el precio del lote 7.  "))
        assert r.status == 201
        await tel.receive()
        assert (await (await c.get("/sesiones")).json())[0]["objetivo"] == "Cerrar el precio del lote 7."
        await tel.close()
    correr(prueba)


def test_avatar_por_reunion_2d_por_defecto(monkeypatch):
    pods = []

    async def guarda(pod):
        pods.append({e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]})

    monkeypatch.setattr(nova.kube, "crear", guarda)
    monkeypatch.setattr(nova.kube, "AVATAR_WS", "ws://avatar:8790/ws")

    async def prueba(c):
        reunion = {"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij", "ttl_s": 60}
        r = await c.post("/sesiones", json=dict(reunion, avatar="4d"))
        assert r.status == 400 and "3d" in await r.text()
        assert (await c.post("/sesiones", json=reunion)).status == 201
        assert (await c.post("/sesiones", json=dict(reunion, avatar="3d", cara="daniel",
                                                    cuenta="cuenta-secundaria@example.com"))).status == 201  # la otra cuenta: una a la vez
        assert (await c.post("/sesiones", json=dict(reunion, cara="mal nombre"))).status == 400
        # la url la llevan los dos pods: uno que arrancó en 2d tiene que poder encender la cara en marcha (INFRA-1320)
        assert [p["NOVA_AVATAR_WS"] for p in pods] == ["ws://avatar:8790/ws"] * 2
        assert [p["NOVA_AVATAR_MODO"] for p in pods] == ["2d", "3d"]  # con qué vídeo arranca cada reunión
        assert [p["NOVA_CARA"] for p in pods] == ["leila", "daniel"]  # la cara que el puente pedirá (INFRA-1320)
        assert [x["avatar"] for x in await (await c.get("/sesiones")).json()] == ["2d", "3d"]
    correr(prueba)


def test_ajuste_de_voz_idioma_y_video_con_la_sesion_en_marcha(monkeypatch):
    monkeypatch.setattr(nova, "NUMEROS", {"+34600000001"})
    monkeypatch.setattr(nova, "TELEFONO_TOKEN", "t")

    async def prueba(c):
        tel = await c.ws_connect("/ws/telefono", headers={"Authorization": "Bearer t"})
        await asyncio.sleep(0.05)
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001", "ttl_s": 60})
        sid = (await r.json())["id"]
        await tel.receive()  # la orden de marcar
        cerebro = types.SimpleNamespace(voz="daniel", idioma="es")
        nova.sesiones[sid]["cerebro"] = cerebro  # lo que corre() pone cuando la llamada empieza
        r = await c.patch(f"/sesiones/{sid}", json={"voz": "leila", "idioma": "en", "avatar": "3d", "cara": "daniel"})
        assert await r.json() == {"voz": "leila", "idioma": "en", "avatar": "3d", "cara": "daniel"}
        assert (cerebro.voz, cerebro.idioma) == ("leila", "en")  # el habla siguiente ya sale con la voz nueva
        e = (await (await c.get(f"/sesiones/{sid}/estado")).json())["eventos"][-1]
        assert e["evento"] == "ajuste" and e["avatar"] == "3d"
        for mal in ({"avatar": "4d"}, {"idioma": "fr"}, {"cara": "../etc"}, {"voz": "con espacio"}, {"modelo": "x"}):
            assert (await c.patch(f"/sesiones/{sid}", json=mal)).status == 400, mal
        await c.delete(f"/sesiones/{sid}")
        assert (await c.patch(f"/sesiones/{sid}", json={"voz": "daniel"})).status == 409  # terminada
        await tel.close()
    correr(prueba)


def test_modo_agente_exige_flag_reunion_ruta_y_cerebro(monkeypatch):
    """INFRA-1382 C1: `modo`/`ruta` con sus 400 y su 409; sin `modo`, la sesión es la de hoy."""
    reunion = {"tipo": "reunion", "destino": "https://meet.google.com/abc-defg-hij", "ttl_s": 60}

    async def sin_pod(*_a):
        return None

    monkeypatch.setattr(nova.kube, "crear", sin_pod)

    async def prueba(c):
        for cuerpo, motivo in ((dict(reunion, modo="escritor"), "modo"),
                               (dict(reunion, ruta="claude"), "modo agente"),       # ruta sin agente no vale
                               (dict(reunion, modo="agente"), "NOVA_MODO_AGENTE")):  # llega apagado
            r = await c.post("/sesiones", json=cuerpo)
            assert r.status == 400 and motivo in await r.text(), cuerpo
        monkeypatch.setattr(nova, "MODO_AGENTE", True)
        r = await c.post("/sesiones", json={"tipo": "llamada", "destino": "+34600000001", "modo": "agente"})
        assert r.status == 400 and "solo reuniones" in await r.text()  # el teléfono no lo ha probado nadie
        r = await c.post("/sesiones", json=dict(reunion, modo="agente", ruta="gpt-6-luna"))
        assert r.status == 400 and "litellm" in await r.text()
        r = await c.post("/sesiones", json=dict(reunion, modo="agente", ruta="claude", herramientas="personal"))
        assert r.status == 400 and "nada sale del clúster" in await r.text()  # C1 de INFRA-1248, no solo el nombre
        r = await c.post("/sesiones", json=dict(reunion, modo="agente"))
        assert r.status == 409 and "NOVA_CLI_IMAGE" in await r.text()  # sin imagen no hay cerebro
        monkeypatch.setattr(nova, "CLI_IMAGEN", "ghcr.io/pocharlies-org/nova-cerebro@sha256:0")
        r = await c.post("/sesiones", json=dict(reunion, modo="agente"))
        assert r.status == 201
        s = (await (await c.get("/sesiones")).json())[0]
        assert (s["modo"], s["ruta"]) == ("agente", "litellm")  # la ruta por defecto del CLI
        assert (await c.post("/sesiones", json=dict(reunion, cuenta="cuenta-secundaria@example.com"))).status == 201  # lectura sigue igual
        assert (await (await c.get("/sesiones")).json())[1]["modo"] == "lectura"
    correr(prueba)


def test_reunion_sin_destino_la_crea_nova_y_devuelve_el_codigo(monkeypatch):
    """DGX-2052: sin destino Chrome abre /new; la extensión manda `sala` y el código queda en /sesiones y /estado."""
    pods = []

    async def crear(pod):
        pods.append(pod)

    async def borrar(*_a, **_k):
        return None

    monkeypatch.setattr(nova.kube, "crear", crear)
    monkeypatch.setattr(nova.kube, "borrar", borrar)

    async def prueba(c):
        env = lambda pod: {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
        r = await c.post("/sesiones", json={"tipo": "reunion", "ttl_s": 60})
        assert r.status == 201
        sid = (await r.json())["id"]
        assert env(pods[0])["URL"] == ""  # el entrypoint abre https://meet.google.com/new
        assert (await (await c.get("/sesiones")).json())[0]["destino"] == ""  # aún sin código
        ws = await c.ws_connect(f"/ws/{sid}")
        await ws.send_str(json.dumps({"evento": "hola", "tipo": "reunion",
                                      "audio_in": ENTRA, "audio_out": SALE}))
        await ws.send_str(json.dumps({"evento": "sala", "url": "https://meet.google.com/abc-defg-hij"}))
        await ws.send_str(json.dumps({"evento": "sala", "url": "https://evil.example/x"}))  # no pisa el bueno
        await asyncio.sleep(0.1)
        url = "https://meet.google.com/abc-defg-hij"
        assert (await (await c.get("/sesiones")).json())[0]["destino"] == url
        e = await (await c.get(f"/sesiones/{sid}/estado")).json()
        assert e["destino"] == url and [x["evento"] for x in e["eventos"]].count("sala") == 2
        await ws.close()
        await c.delete(f"/sesiones/{sid}")
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "nueva", "ttl_s": 60})
        assert r.status == 201 and env(pods[1])["URL"] == ""
        r = await c.post("/sesiones", json={"tipo": "reunion", "destino": "https://evil.example/x"})
        assert r.status == 400  # la URL inválida se rechaza aunque la cuenta esté ocupada
    correr(prueba)

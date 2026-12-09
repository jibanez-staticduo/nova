"""El daemon del pod del cerebro (INFRA-1382): un `POST /pensar` = el «pensar» de un turno, con las frases saliendo.

Es lo único que escucha dentro de `nova-cerebro-<sesión>`. El oído y la boca no están aquí: el motor transcribe, manda
el texto de la vuelta y va hablando lo que este daemon devuelve por NDJSON — y sigue haciendo su carrera rápida, que
necesita el HTTP del motor. El pod no tiene secretos (el bearer es el id de la sesión), ni ServiceAccount, ni más salida
que el motor: el spec está en `kube.pod_cerebro` y la red en `k8s/base/network-cerebro.yaml`. La lista de herramientas
que se le enseña al CLI se pide al guard: lo que el motor permite es exactamente lo que el CLI puede nombrar.
"""
import json
import os

import aiohttp
from aiohttp import web

from . import cli

TOKEN = os.environ.get("NOVA_TOKEN", "")
GUARDIA_URL = os.environ.get("NOVA_GUARDIA_URL", "")
PUERTO = int(os.environ.get("PORT", "8090"))
cli.CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR", cli.CONFIG_DIR)  # lo fija el spec del pod


def _cab():
    return {"Authorization": f"Bearer {TOKEN}"}


def _entorno() -> dict:
    """En el pod mandan la base y el token del env: el CLI habla con el relay del motor, no con LiteLLM directamente."""
    return {**cli.entorno(), "ANTHROPIC_BASE_URL": os.environ["ANTHROPIC_BASE_URL"], "ANTHROPIC_AUTH_TOKEN": TOKEN}


async def _permitidas(http) -> tuple[str, ...]:
    async with http.post(GUARDIA_URL, headers=_cab(),
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) as r:
        r.raise_for_status()
        return tuple(f"mcp__nova__{t['name']}" for t in (await r.json())["result"]["tools"])


async def sano(_):
    return web.Response(text="ok")


async def pensar(req: web.Request):
    if not TOKEN or req.headers.get("Authorization") != _cab()["Authorization"]:
        raise web.HTTPUnauthorized(text="token")  # fail-closed: sin el id de la sesión no hay cerebro
    mensajes = (await req.json())["mensajes"]
    out = web.StreamResponse()
    out.content_type = "application/x-ndjson"
    await out.prepare(req)

    eventos: list[dict] = []

    def ev(k, **kw):  # lo que pasa dentro del CLI se cuenta al motor, que es donde está el historial
        eventos.append({"evento": k, **kw})  # `ev` es sync (Sesion.ev) y aquí no hay a quién escribir: se vacía abajo

    cerebro = cli.CerebroCLI(None, "daniel", "", ev, "es", None, "",
                             mcp={"mcpServers": {"nova": {"type": "http", "url": GUARDIA_URL, "headers": _cab()}}},
                             env=_entorno())
    try:
        async with aiohttp.ClientSession() as http:  # la lista va por turno: el token del guard es el de la sesión
            cerebro.permitidas = await _permitidas(http)
        async for frase in cerebro._largo_texto(mensajes):  # el seam del que habla la docstring de `cerebros`
            await out.write(json.dumps({"frase": frase}, ensure_ascii=False).encode() + b"\n")
    except Exception as e:  # noqa: BLE001 — el motor lo cuenta y habla su línea de fallo; el pod sigue en pie
        await out.write(json.dumps({"error": repr(e)[:300]}).encode() + b"\n")
    for e in eventos:
        await out.write(json.dumps(e, ensure_ascii=False).encode() + b"\n")
    await out.write_eof()
    return out


def app() -> web.Application:
    a = web.Application()
    a.add_routes([web.post("/pensar", pensar), web.get("/sano", sano)])
    return a


if __name__ == "__main__":
    web.run_app(app(), port=PUERTO)

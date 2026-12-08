"""El guard del modo agente (INFRA-1382 C6/C7): lo único a lo que el pod cerebro tiene ruta.

Es un servidor MCP (streamable HTTP, una respuesta JSON por petición) montado en el motor en su propio puerto: el pod
solo puede llamar a las herramientas de su sesión, y las de escritura pasan por `Sesion.confirmar` —el consentimiento
hablado— antes de reenviarse. No puede vivir en el CLI: en `claude -p` no emite ningún `control_request` de permisos
(medido 15-11, tres configuraciones). Con la NetworkPolicy de `k8s/base/network-cerebro.yaml` el pod no tiene más
egress que este puerto, así que saltarse el gate no es una cuestión de buena voluntad.

El token es el id de la sesión (ya es lo que protege `/estado`): sin él, 401; una sesión terminada, 401.
"""
import json
import os

import aiohttp
from aiohttp import web

from . import cerebros

PUERTO = int(os.environ.get("NOVA_GUARDIA_PUERTO", "3030"))
SESIONES: web.AppKey[dict] = web.AppKey("sesiones", dict)
# La lista exacta que firmó security (INFRA-1386): fuera cualquier otra escritura, y toda la de Confluence.
ESCRITURAS = frozenset({"jira_add_comment", "jira_edit_comment", "jira_create_issue"})
RESUMEN_MAX = 220


def _resumen(nombre: str, args: dict) -> str:
    """Lo que se anuncia: la herramienta y sus argumentos tal cual, no lo que diga el modelo."""
    return f"{nombre} {json.dumps(args, ensure_ascii=False, sort_keys=True)[:RESUMEN_MAX]}"


def _deniega(b_id, texto: str):
    return web.json_response({"jsonrpc": "2.0", "id": b_id,
                              "result": {"content": [{"type": "text", "text": texto}], "isError": True}})


async def mcp(req: web.Request):
    sid = req.match_info["sid"]
    x = req.app[SESIONES].get(sid)
    if not x or x.get("fin") or req.headers.get("Authorization") != f"Bearer {sid}":
        raise web.HTTPUnauthorized(text="token")  # fail-closed: sin el id de la sesión no hay guard
    s, caja = x["sesion"], x["caja"]
    try:
        b = await req.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="json") from None
    metodo, b_id, params = b.get("method"), b.get("id"), b.get("params") or {}
    ok = lambda r: web.json_response({"jsonrpc": "2.0", "id": b_id, "result": r})  # noqa: E731

    if metodo == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "nova-guardia", "version": "1"}})
    if metodo.startswith("notifications/"):
        return web.Response(status=202)
    if metodo == "ping":
        return ok({})
    herramientas = await caja.tools()
    if metodo == "tools/list":
        return ok({"tools": [{"name": e["function"]["name"], "description": e["function"]["description"],
                              "inputSchema": e["function"]["parameters"]} for e in herramientas]})
    if metodo != "tools/call":
        raise web.HTTPBadRequest(text=f"método: {metodo}")
    nombre, args = params.get("name") or "", params.get("arguments") or {}
    if nombre not in {e["function"]["name"] for e in herramientas}:
        return _deniega(b_id, f"herramienta fuera de la sesión: {nombre}")
    if nombre in ESCRITURAS:  # el gate: consentimiento hablado antes de que nada salga del motor
        resumen = _resumen(nombre, args)
        s.ev("escritura_pide", herramienta=nombre, resumen=resumen)
        if await s.confirmar(resumen) != "si":
            s.ev("escritura_bloqueada", motivo="respuesta", resumen=resumen)
            return _deniega(b_id, "denegado: quien habla no lo confirmó")
    return ok({"content": [{"type": "text", "text": await caja.llamar(nombre, args)}], "isError": False})


async def llm(req: web.Request):
    """El relay del LLM (INFRA-1382): el pod del cerebro no tiene la key de LiteLLM ni salida a otro sitio que aquí.

    No es una puerta abierta: el bearer es el id de una sesión viva, y lo único que se puede pedir por él es que el
    modelo piense. A cambio, el pod se queda sin credenciales — lo mismo que firmó security para las herramientas.
    """
    sid = req.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if sid not in req.app[SESIONES]:
        raise web.HTTPUnauthorized(text="token")
    url = cerebros.LLM_URL.removesuffix("/v1/chat/completions") + req.path
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=300)) as c, \
            c.post(url, data=await req.read(), headers={
                "authorization": f"Bearer {cerebros.LLM_KEY}", "x-api-key": cerebros.LLM_KEY,
                "content-type": "application/json",
                "anthropic-version": req.headers.get("anthropic-version", "2023-06-01")}) as r:
        out = web.StreamResponse(status=r.status,
                                 headers={"content-type": r.headers.get("content-type", "application/json")})
        await out.prepare(req)
        async for trozo in r.content.iter_any():
            await out.write(trozo)
    await out.write_eof()
    return out


def app(sesiones: dict) -> web.Application:
    a = web.Application()
    a[SESIONES] = sesiones
    a.router.add_post("/cerebro/{sid}/mcp", mcp)
    a.router.add_post("/v1/messages", llm)  # lo que el CLI llama con ANTHROPIC_BASE_URL apuntando a este puerto
    return a

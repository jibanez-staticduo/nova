"""MCP `nova` (streamable HTTP en /mcp) sobre la API /sesiones del mismo pod. Lo federa AgentGateway en /nova,
que pone el JWT de Keycloak y la política por herramienta; aquí solo se acepta su token de backend."""
import os

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

API = os.environ.get("NOVA_API", "http://127.0.0.1:8080")
TOKEN = os.environ.get("NOVA_MCP_TOKEN", "")
HOSTS = ["localhost:*", "127.0.0.1:*", "nova.nova.svc.cluster.local", "nova.nova.svc.cluster.local:*"]

mcp = FastMCP("nova", instructions=(
    "Nova es el agente de voz de la casa: entra en una reunión de Google Meet o llama por teléfono, escucha y "
    "contesta con el LLM. `nueva_sesion` la mete en la reunión o marca; `estado` da lo que ha oído y dicho; "
    "`salir` cuelga. Las llamadas solo van a números de la lista permitida, una a la vez y con tope diario."),
    transport_security=TransportSecuritySettings(allowed_hosts=HOSTS,
                                                 allowed_origins=[f"http://{h}" for h in HOSTS]))


async def _api(metodo: str, ruta: str, cuerpo: dict | None = None) -> dict:
    async with httpx.AsyncClient(base_url=API, timeout=60) as c:
        r = await c.request(metodo, ruta, json=cuerpo)
    if r.status_code >= 400:
        return {"error": r.status_code, "detalle": r.text[:300]}
    return r.json()


@mcp.tool()
async def nueva_sesion(tipo: str, destino: str, persona: str = "nova", voz: str = "", idioma: str = "",
                       herramientas: str = "ninguno", modelo: str = "", objetivo: str = "", avatar: str = "2d",
                       modo: str = "", ruta: str = "") -> dict:
    """Mete a Nova en una reunión (tipo="reunion", destino=URL https://meet.google.com/...) o hace una llamada
    (tipo="llamada", destino=número de la lista permitida, p. ej. +34600000001). `persona`: el perfil (nombre,
    soul, voz, idioma y presentación, del ConfigMap nova-perfiles); un nombre desconocido devuelve la lista.
    `voz` (id de omnivoice) e `idioma` (es | en | ru, con el que empieza; después contesta en el que le hablen)
    sustituyen a los del perfil solo para esta sesión. `herramientas`: ninguno | skirmshop | personal | empresa,
    lo que puede consultar en solo lectura (memoria, Jira/Confluence, internet) según la reunión. `modelo`: el LLM
    que contesta (anthropic-haiku-5-5 | alibaba-q38-flash | qwen38-flash-next); vacío = el del perfil o, si no tiene,
    Haiku contra Alibaba a ver quién contesta antes. Con herramientas solo contesta el residente. `objetivo`: de qué
    va la reunión (máx. 4000 caracteres); Nova lo tiene presente toda la sesión, junto a todo lo que se dice. `avatar`
    (solo reuniones): 2d = el robot (por defecto) | 3d = la cara realista, si no la usa otra reunión. `modo`: lectura
    (por defecto: solo puede consultar) | agente (por debajo es un Claude CLI, y puede escribir si Nova lo anuncia en
    voz y quien habla lo confirma); el modo agente está apagado hasta INFRA-1382 y solo vale en reuniones. `ruta` (solo
    con modo agente): litellm (por defecto) | claude (la cuenta con suscripción; imposible con un banco de memoria
    cargado). Devuelve {id}."""
    return await _api("POST", "/sesiones", {"tipo": tipo, "destino": destino, "persona": persona, "voz": voz,
                                            "idioma": idioma, "herramientas": herramientas, "modelo": modelo,
                                            "objetivo": objetivo, "avatar": avatar, "modo": modo, "ruta": ruta})


@mcp.tool()
async def estado(id: str) -> dict:
    """Lo que ha pasado en la sesión: si sigue viva, lo que oyó, lo que dijo y la latencia de cada turno."""
    x = await _api("GET", f"/sesiones/{id}/estado")
    if "eventos" in x:  # solo lo que sirve a quien pregunta; el resto (rtp, pantalla) es del smoke test
        x["eventos"] = [e for e in x["eventos"] if e["evento"] in
                        ("creada", "dentro", "llamada", "oye", "dice", "empieza_a_hablar", "callada", "terminada", "error",
                         "herramientas", "herramienta", "herramientas_sin_secreto", "herramientas_fuente_caida",
                         # INFRA-1382: lo que se pidió escribir, lo que se anunció y cómo acabó (C4)
                         "escritura_pide", "escritura_anuncia", "escritura_respuesta", "escritura_bloqueada")]
    return x


@mcp.tool()
async def salir(id: str) -> dict:
    """Saca a Nova de la reunión («Leave call») o cuelga la llamada."""
    return await _api("DELETE", f"/sesiones/{id}")


class Bearer:
    """ASGI sin buffer (un BaseHTTPMiddleware rompería el streaming). Sin token configurado, cierra todo."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/healthz":
            h = dict(scope.get("headers") or [])
            if not TOKEN or h.get(b"authorization", b"").decode() != f"Bearer {TOKEN}":
                await JSONResponse({"error": "token"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def crear() -> Starlette:
    http = mcp.streamable_http_app()
    return Starlette(routes=[Route("/healthz", lambda r: JSONResponse({"ok": True})), *http.routes],
                     lifespan=lambda a: http.router.lifespan_context(http))


if __name__ == "__main__":
    uvicorn.run(Bearer(crear()), host="0.0.0.0", port=int(os.environ.get("PORT", "3020")))

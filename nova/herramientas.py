"""Herramientas del cerebro (INFRA-1245): memoria (Hindsight), Jira/Confluence y búsqueda web.

Cada sesión lleva un perfil (Dani, 10-11) que fija qué fuentes ve Nova. Las fuentes MCP van por AgentGateway con un
client Keycloak propio por fuente (un secreto filtrado abre un solo banco, patrón hindsight-reader-clients); que
ninguna escriba lo garantiza el gateway (ningún client lleva rol agentgateway-write), y aquí además solo se anuncian
al LLM las lecturas de la lista, salvo las tres escrituras de abajo. Una fuente sin secreto no se ofrece: Nova
contesta sin ella.

Las tres escrituras que firmó security (INFRA-1386) están en la lista de `atlassian` pero **no se anuncian salvo que
la sesión sea de modo agente**, y ni aun así las ejecuta esta caja: las pasa el guard (`nova/guardia.py`), que es
donde está el consentimiento hablado. Mientras el client `nova-atlassian` no tenga el grant del gateway, una
escritura autorizada responde con el 403 del gateway — es el estado de hoy, fail-closed a propósito.
"""
import asyncio
import json
import os
import time
from dataclasses import dataclass

import aiohttp
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from .guardia import ESCRITURAS

GATEWAY = os.environ.get("NOVA_GATEWAY_URL", "http://agentgateway-mcp.agentgateway.svc.cluster.local:3000")
TOKEN_URL = os.environ.get("NOVA_TOKEN_URL", "https://auth-next.example.com/realms/mi-realm/protocol/openid-connect/token")
SEARXNG = os.environ.get("NOVA_SEARXNG_URL", "http://searxng.chat.svc.cluster.local:8080/search")
TEXTO_MAX = 4000  # lo que vuelve de una herramienta al LLM: más solo alarga el primer token
# recall trae 12 parámetros y por defecto budget=high (5 s, 23 KB medidos el 10-11): para voz, solo la consulta
RECALL = ({"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
          {"budget": "low", "max_tokens": 1200})


@dataclass(frozen=True)
class Fuente:
    ruta: str              # ruta de AgentGateway
    client: str            # client Keycloak (client-credentials); su secreto en NOVA_SECRETO_<CLIENT>
    herramientas: dict     # nombre en el MCP -> nombre que ve el LLM (dos bancos comparten `recall`)
    simples: tuple = ()    # herramientas que el LLM ve con RECALL[0] y que llevan RECALL[1] fijos


def _banco(b):
    return Fuente(f"/hindsight-{b}", f"nova-hindsight-{b}", {"recall": f"memoria_{b.replace('-', '_')}"}, ("recall",))


FUENTES = {
    "hindsight-tienda": _banco("tienda"),
    "hindsight-claude-personal": _banco("claude-personal"),
    "hindsight-personal": _banco("personal"),
    "hindsight-empresa": _banco("empresa"),
    # las tres escrituras de la lista de security (INFRA-1386); solo se anuncian en modo agente y solo las reenvía el guard
    "atlassian": Fuente("/atlassian", "nova-atlassian", {t: t for t in (
        "jira_get_issue", "jira_search", "confluence_search", "confluence_get_page",
        "jira_add_comment", "jira_edit_comment", "jira_create_issue")}),
}
PERFILES = {
    "ninguno": (),
    "skirmshop": ("web", "hindsight-tienda", "hindsight-claude-personal", "atlassian"),
    "personal": ("web", "hindsight-personal", "hindsight-claude-personal", "atlassian"),
    # shortcut: sin Jira de CloudBlue (no hay backend ni credencial de backend@example.com); entra al haberlos
    "empresa": ("web", "hindsight-empresa", "hindsight-personal"),
}
WEB = {"type": "function", "function": {
    "name": "buscar_web", "description": "Busca en internet (actualidad, datos públicos). Devuelve títulos, URL y resumen.",
    "parameters": {"type": "object", "properties": {"consulta": {"type": "string"}}, "required": ["consulta"]}}}
_tokens: dict[str, tuple[str, float]] = {}


def _secreto(client: str) -> str:
    return os.environ.get("NOVA_SECRETO_" + client.upper().replace("-", "_"), "")


async def _token(http: aiohttp.ClientSession, client: str) -> str:
    tok, caduca = _tokens.get(client, ("", 0.0))
    if time.monotonic() < caduca:
        return tok
    form = {"grant_type": "client_credentials", "client_id": client, "client_secret": _secreto(client)}
    async with http.post(TOKEN_URL, data=form) as r:
        r.raise_for_status()
        d = await r.json()
    _tokens[client] = (d["access_token"], time.monotonic() + d.get("expires_in", 60) - 30)
    return d["access_token"]


async def _mcp(http, fuente: Fuente, metodo: str, *args):
    cab = {"Authorization": f"Bearer {await _token(http, fuente.client)}"}
    async with streamablehttp_client(GATEWAY + fuente.ruta, headers=cab, timeout=15) as (rd, wr, _):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            return await getattr(s, metodo)(*args)


def _corta(x: str) -> str:
    return x if len(x) <= TEXTO_MAX else x[:TEXTO_MAX] + " …[cortado]"


class Caja:
    """Las herramientas de una sesión: sus esquemas para el LLM y la llamada por nombre."""

    def __init__(self, http: aiohttp.ClientSession, perfil: str, ev, escrituras: frozenset = frozenset()):
        self.http, self.ev, self.escrituras = http, ev, escrituras
        self.fuentes = [f for f in PERFILES[perfil] if f == "web" or _secreto(FUENTES[f].client)]
        if faltan := set(PERFILES[perfil]) - set(self.fuentes):
            ev("herramientas_sin_secreto", fuentes=sorted(faltan))
        self.esquemas: list[dict] = []
        self._donde: dict[str, tuple[Fuente, str]] = {}
        self._listo = asyncio.ensure_future(self._preparar())  # en paralelo con la presentación

    async def tools(self) -> list[dict]:
        await self._listo
        return self.esquemas

    async def _preparar(self):
        """Lista las herramientas de cada fuente (una vez por sesión) y se queda con las de la lista."""
        async def una(nombre):
            if nombre == "web":
                return [WEB]
            f = FUENTES[nombre]
            r = await _mcp(self.http, f, "list_tools")
            out = []
            for t in r.tools:
                # una escritura solo se anuncia si la sesión es de modo agente; si no, el modelo no sabe que existe
                if t.name in f.herramientas and (t.name not in ESCRITURAS or t.name in self.escrituras):
                    alias = f.herramientas[t.name]
                    self._donde[alias] = (f, t.name)
                    desc = (t.description or "")[:300]
                    if alias.startswith("memoria_"):
                        desc = f"Memoria «{f.ruta.removeprefix('/hindsight-')}»: busca lo que se sabe sobre un tema. " + desc
                    esquema = RECALL[0] if t.name in f.simples else t.inputSchema
                    out.append({"type": "function", "function": {"name": alias, "description": desc,
                                                                 "parameters": esquema}})
            return out
        for nombre, r in zip(self.fuentes, await asyncio.gather(*map(una, self.fuentes), return_exceptions=True)):
            if isinstance(r, BaseException):  # una fuente caída no deja a Nova sin las demás
                self.ev("herramientas_fuente_caida", fuente=nombre, motivo=repr(r)[:200])
            else:
                self.esquemas += r
        self.ev("herramientas", perfil=self.fuentes, n=len(self.esquemas))

    async def llamar(self, nombre: str, args: dict) -> str:
        t = time.monotonic()
        try:
            if nombre == "buscar_web":
                async with self.http.get(SEARXNG, params={"q": args.get("consulta", ""), "format": "json"}) as r:
                    r.raise_for_status()
                    res = (await r.json()).get("results", [])[:5]
                out = json.dumps([{k: x.get(k) for k in ("title", "url", "content")} for x in res], ensure_ascii=False)
            elif nombre in self._donde:
                f, real = self._donde[nombre]
                r = await _mcp(self.http, f, "call_tool", real, {**args, **RECALL[1]} if real in f.simples else args)
                out = "\n".join(getattr(c, "text", "") for c in r.content)
            else:
                out = f"herramienta desconocida: {nombre}"
        except Exception as e:  # noqa: BLE001 — el LLM recibe el fallo y lo dice; la sesión sigue
            out = f"error: {type(e).__name__}: {str(e)[:200]}"
        self.ev("herramienta", nombre=nombre, args=args, s=round(time.monotonic() - t, 2), bytes=len(out))
        return _corta(out)

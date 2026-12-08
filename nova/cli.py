"""El cerebro del modo agente (INFRA-1382): un turno del CLI de Claude, con el residente por LiteLLM.

El CLI solo piensa: el oído y la boca son los heredados de `CerebroCadena` (STT/TTS) y las herramientas las ejecuta el
motor, que es donde está el consentimiento hablado. Medido con el CLI 2.1.325 contra LiteLLM con `qwen38-flash-next`
y un MCP del gateway: en `claude -p` **no salta ningún `control_request` de permisos** — con `--permission-mode
default`, con `--permission-prompts none` y nombrando una herramienta de permiso, `Bash`, `Read`, `ToolSearch` y una
herramienta MCP fuera de `--allowedTools` se ejecutaron igual (0 peticiones en tres configuraciones). El gate no puede
vivir en el CLI: vive en el guard del motor (`/cerebro/{sid}`), que es además lo único a lo que el pod cerebro tiene
ruta. Lo que sí se le pide al CLI es la lista de herramientas: `--allowedTools` una por bandera y
`--disallowedTools` repetida (con la lista por comas no quita nada; medido).

Dos cosas más, medidas, van en el env y no en la línea de mando: `--model qwen38-flash-next` el CLI lo rechaza
(`claude-code:unrecognized_model`), así que el modelo se pasa por `ANTHROPIC_MODEL` y sus `ANTHROPIC_DEFAULT_*`; y el
token Keycloak de las cabeceras MCP caduca, por eso el `--mcp-config` se escribe en cada turno.
"""
import asyncio
import contextlib
import hashlib
import json
import os
import shlex
import signal
import time
from typing import AsyncIterator

import aiohttp

from nova import cerebros

CLI = shlex.split(os.environ.get("NOVA_CLI_CMD", "claude"))
TIMEOUT_S = float(os.environ.get("NOVA_CLI_TIMEOUT_S", "120"))
CONFIG_DIR = os.environ.get("NOVA_CLI_HOME", "/tmp/nova-cli")
# Lo que el CLI no debe tener nunca: su propio sistema de ficheros y su red propia. Las herramientas de Nova son las
# del guard; `ToolSearch` carga las diferidas del propio CLI (apareció en el spike con la lista cerrada).
PROHIBIDAS = ("Bash", "Write", "Edit", "Read", "Glob", "Grep", "NotebookEdit", "WebFetch", "WebSearch", "Task",
              "ToolSearch", "AskUserQuestion", "ExitPlanMode")


def base_url() -> str:
    """La raíz de LiteLLM a partir de `NOVA_LLM_URL` (el CLI habla por `/v1/messages`, no por chat/completions)."""
    return cerebros.LLM_URL.removesuffix("/v1/chat/completions")


def entorno() -> dict[str, str]:
    """El modelo por env: `--model` con un nombre que no sea de Anthropic el CLI lo rechaza (medido 15-11)."""
    e = {**os.environ, "ANTHROPIC_BASE_URL": base_url(), "ANTHROPIC_AUTH_TOKEN": cerebros.LLM_KEY,
         "CLAUDE_CONFIG_DIR": CONFIG_DIR}
    for k in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        e[k] = cerebros.LOCAL
    return e


async def _lineas(r) -> AsyncIterator[bytes]:
    """Las líneas del CLI sin el tope de 64 KiB de `readline`, que un `tool_result` del guard rebasa (medido 15-11)."""
    buf = b""
    while trozo := await r.read(1 << 20):
        buf += trozo
        while (i := buf.find(b"\n")) >= 0:
            yield buf[:i + 1]
            buf = buf[i + 1:]
    if buf:
        yield buf


def guion(mensajes: list[dict]) -> str:
    """Lo que se dijo en voz alta, que es la única memoria del turno: el CLI no tiene estado entre turnos."""
    vuelta = "\n".join(f"{'Nova' if m['role'] == 'assistant' else 'Interlocutor'}: {m['content']}"
                       for m in mensajes[1:] if m.get("content"))
    return vuelta or (mensajes[-1].get("content") or "")


class CerebroCLI(cerebros.CerebroCadena):
    """Un proceso del CLI por turno: los deltas de texto van al splitter de frases heredado."""

    def __init__(self, http, voz: str, contexto_asr: str, ev, idioma: str = "es", caja=None, modelo: str = "",
                 mcp: dict | None = None, permitidas: tuple = (), timeout: float = TIMEOUT_S, env: dict | None = None):
        super().__init__(http, voz, contexto_asr, ev, idioma, caja, modelo)
        # `env` es para el pod del cerebro (cerebrod), donde la base y el token del CLI son los del relay del motor
        self.mcp, self.permitidas, self.timeout, self.env = mcp or {"mcpServers": {}}, tuple(permitidas), timeout, env

    def comando(self, config: str, sistema: str) -> list[str]:
        cmd = [*CLI, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--permission-mode", "default", "--permission-prompts", "none",
               "--strict-mcp-config", "--mcp-config", config, "--system-prompt", sistema]
        # una bandera por herramienta: `--disallowedTools Bash,Write` no quita ninguna (medido 15-11)
        return cmd + sum([["--allowedTools", t] for t in self.permitidas], []) \
            + sum([["--disallowedTools", t] for t in PROHIBIDAS], [])

    async def _largo_texto(self, mensajes: list[dict]):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        config = f"{CONFIG_DIR}/mcp-{os.getpid()}-{time.monotonic_ns()}.json"
        with open(config, "w", encoding="utf-8") as f:  # el token va acuñado nuevo en cada turno
            json.dump(self.mcp, f)
        p = await asyncio.create_subprocess_exec(*self.comando(config, mensajes[0]["content"]),
                                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 stderr=None,  # hereda: el error del CLI va al log del pod
                                                 env=self.env or entorno(), cwd=CONFIG_DIR,
                                                 start_new_session=True)  # cwd limpio: desde un repo el CLI carga sus hooks
        t = time.monotonic()
        self.ev("cli_arranca", modelo=cerebros.LOCAL)
        try:
            try:
                async with asyncio.timeout(self.timeout):
                    # el CLI no suelta ni el `init` hasta que le llega el turno: primero se escribe (medido 15-11)
                    p.stdin.write((json.dumps({"type": "user", "message": {"role": "user", "content": [
                        {"type": "text", "text": guion(mensajes)}]}}) + "\n").encode())
                    await p.stdin.drain()
                    p.stdin.close()  # un turno por proceso: con stdin abierto el CLI se queda esperando el siguiente
                    async for frase in cerebros._en_frases(self._deltas(p, t)):
                        yield frase
            except TimeoutError:
                self.ev("cli_timeout", s=round(time.monotonic() - t, 1))
                raise RuntimeError(f"el CLI no cerró el turno en {self.timeout:.0f} s")  # habla fallo_cerebro
        finally:
            with contextlib.suppress(Exception):
                p.stdin.close()  # cerrada por aquí: si no, el transporte la cierra al morir el loop y grita
            # node deja hijos: se mata el grupo, no el proceso (C7)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.unlink(config)

    async def _deltas(self, p, t0: float) -> AsyncIterator[str]:
        vueltas = 0
        async for linea in _lineas(p.stdout):
            try:
                d = json.loads(linea)
            except json.JSONDecodeError:
                continue
            tipo = d.get("type")
            if tipo == "stream_event":
                e = d.get("event") or {}
                if e.get("type") == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
                    yield e["delta"]["text"]
            elif tipo == "assistant":
                for c in (d.get("message") or {}).get("content", []):
                    if c.get("type") == "tool_use":
                        vueltas += 1
                        self.ev("cli_herramienta", nombre=c.get("name"),
                                args_sha=hashlib.sha256(json.dumps(c.get("input"), sort_keys=True,
                                                                   ensure_ascii=False).encode()).hexdigest()[:12])
            elif tipo == "result":
                self.ev("cli_turno", vueltas=vueltas, s=round(time.monotonic() - t0, 1),
                        error=bool(d.get("is_error")))
                return  # un proceso por turno: el CLI sigue vivo esperando el siguiente, aquí se acaba
        raise RuntimeError("el CLI cerró sin dar el resultado del turno")  # el binario murió a mitad


class CerebroRemoto(cerebros.CerebroCadena):
    """El cerebro del motor cuando el CLI vive en su pod (INFRA-1382): el turno va por HTTP y vuelven las frases.

    La carrera rápida sigue en el motor (es lo que necesita su `http`); lo único que cruza al pod es el «pensar» largo,
    que es donde está el CLI. Los eventos del CLI vuelven tras las frases y se anotan en la sesión: el historial de
    `/estado` es el mismo con el cerebro dentro o fuera del proceso.
    """

    def __init__(self, http, voz: str, contexto_asr: str, ev, idioma: str = "es", caja=None, modelo: str = "",
                 url: str = "", token: str = ""):
        super().__init__(http, voz, contexto_asr, ev, idioma, caja, modelo)
        self.url, self.token = url, token

    async def _largo_texto(self, mensajes: list[dict]) -> AsyncIterator[str]:
        for intento in (0, 1):  # con la sesión recién creada el pod puede estar arrancando: un reintento, sin vigilarlo
            try:
                async with self.http.post(self.url, json={"mensajes": mensajes},
                                          headers={"Authorization": f"Bearer {self.token}"}) as r:
                    if r.status >= 400:
                        raise RuntimeError(f"cerebro {r.status}: {(await r.text())[:200]}")
                    async for linea in r.content:
                        d = json.loads(linea)
                        if "frase" in d:
                            yield d["frase"]
                        elif "error" in d:
                            raise RuntimeError(d["error"])
                        else:
                            self.ev(d.pop("evento"), **d)
                return
            except aiohttp.ClientError as e:
                if intento:
                    raise
                self.ev("cerebro_reintenta", motivo=str(e)[:120])
                await asyncio.sleep(2)

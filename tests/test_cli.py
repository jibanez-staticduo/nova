"""`CerebroCLI` con un CLI de mentira: stream-json → frases, grupo muerto al cortar, presupuesto y línea de mando.

El formato es el que habla el CLI real (medido el 15-11 contra LiteLLM con `qwen38-flash-next`): `stream_event` con
`content_block_delta`, `assistant` con `tool_use` y un `result` al cerrar.
"""
import asyncio
import json
import os
import time

from nova import cli

FALSA = os.path.join(os.path.dirname(__file__), "cli_falsa.py")
LARGA = "Esto es una frase del turno del CLI que pasa holgadamente de cuarenta caracteres. "
CORTA = "Y la segunda, que también pasa del mínimo para que el TTS no la estropee."


def guion(tmp_path, pasos, monkeypatch):
    f = tmp_path / "guion.json"
    f.write_text(json.dumps(pasos), encoding="utf-8")
    monkeypatch.setenv("NOVA_CLI_GUION", str(f))


def deltas(texto, trozo=18):
    return [{"type": "stream_event", "event": {"type": "content_block_delta",
                                               "delta": {"type": "text_delta", "text": texto[i:i + trozo]}}}
            for i in range(0, len(texto), trozo)]


def cerebro(tmp_path, monkeypatch, timeout=10.0, permitidas=("mcp__guardia__jira_get_issue",)):
    monkeypatch.setattr(cli, "CLI", ["python3", FALSA])
    monkeypatch.setattr(cli, "CONFIG_DIR", str(tmp_path))
    eventos = []
    return cli.CerebroCLI(None, "daniel", "", lambda *a, **kw: eventos.append([a, kw]),
                          mcp={"mcpServers": {"guardia": {"url": "http://x/guardia"}}},
                          permitidas=permitidas, timeout=timeout), eventos


async def _frases(c, n=None):
    gen = c._largo_texto([{"role": "system", "content": "Eres Nova."},
                         {"role": "user", "content": "¿En qué nodo corre Paseo?"}])
    salida = []
    async for f in gen:
        salida.append(f)
        if n is not None and len(salida) >= n:
            break
    return salida


def test_los_deltas_del_cli_salen_por_frases_con_el_minimo_de_siempre(tmp_path, monkeypatch):
    c, evs = cerebro(tmp_path, monkeypatch)
    guion(tmp_path, deltas(LARGA + CORTA), monkeypatch)

    async def main():
        try:
            return await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    assert asyncio.run(main()) == [LARGA.strip(), CORTA.strip()]
    assert [e[1]["modelo"] for e in evs if e[0][0] == "cli_arranca"] == ["qwen38-flash-next"]


def test_cada_herramienta_que_pide_el_cli_deja_su_huella(tmp_path, monkeypatch):
    c, evs = cerebro(tmp_path, monkeypatch)
    guion(tmp_path, [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__guardia__jira_add_comment",
         "input": {"issue": "INFRA-1", "texto": "hola"}}]}}, *deltas(CORTA)], monkeypatch)

    async def main():
        try:
            return await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    asyncio.run(main())
    huella = [e[1] for e in evs if e[0][0] == "cli_herramienta"]
    assert huella[0]["nombre"] == "mcp__guardia__jira_add_comment"
    assert len(huella[0]["args_sha"]) == 12  # se audita la llamada, no lo que diga el modelo


def test_el_turno_del_cli_se_apunta_con_sus_vueltas_y_su_fallo(tmp_path, monkeypatch):
    c, evs = cerebro(tmp_path, monkeypatch)
    guion(tmp_path, [*deltas(CORTA), {"type": "result", "is_error": True, "num_turns": 4}], monkeypatch)

    async def main():
        try:
            return await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    asyncio.run(main())
    cuenta = [e[1] for e in evs if e[0][0] == "cli_turno"]
    assert len(cuenta) == 1 and cuenta[0]["error"] is True


def test_el_turno_que_no_cierra_no_deja_a_Nova_muda(tmp_path, monkeypatch):
    c, evs = cerebro(tmp_path, monkeypatch, timeout=0.4)
    guion(tmp_path, [{"s": 5}, *deltas(CORTA)], monkeypatch)

    async def main():
        try:
            await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    try:
        asyncio.run(main())
        raise AssertionError("tenía que cortar el presupuesto del turno")
    except RuntimeError as e:
        assert "el CLI no cerró el turno" in str(e)
    assert [e[0][0] for e in evs][-1] == "cli_timeout"


def test_cortar_un_turno_mata_al_grupo_del_cli(tmp_path, monkeypatch):
    c, _ = cerebro(tmp_path, monkeypatch)
    guion(tmp_path, deltas(LARGA + CORTA), monkeypatch)
    monkeypatch.setenv("NOVA_CLI_HIJO", "1")
    pgid = tmp_path / "pgid"
    monkeypatch.setenv("NOVA_CLI_PGID", str(pgid))

    async def main():
        salida = await _frases(c, 1)
        await asyncio.sleep(0.2)  # que el transporte del proceso se finalize con el loop vivo
        return salida

    assert asyncio.run(main()) == [LARGA.strip()]
    grupo = int(pgid.read_text(encoding="utf-8"))
    for _ in range(60):  # el SIGKILL al grupo es inmediato; se espera a que el kernel lo retire
        try:
            os.killpg(grupo, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError("el grupo del CLI sigue vivo: node deja hijos y el barge-in no los corta (C7)")


def test_una_linea_grande_del_cli_no_rompe_el_turno(tmp_path, monkeypatch):
    """Un `tool_result` del guard cabe holgado de los 64 KiB por defecto del stream (petaba, medido 15-11)."""
    c, evs = cerebro(tmp_path, monkeypatch)
    grande = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__guardia__recall", "input": {"p": "A" * 100_000}}]}}
    guion(tmp_path, [grande, *deltas(CORTA)], monkeypatch)

    async def main():
        try:
            return await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    assert asyncio.run(main()) == [CORTA.strip()]
    assert [e[1]["nombre"] for e in evs if e[0][0] == "cli_herramienta"] == ["mcp__guardia__recall"]


def test_el_result_del_cli_cierra_el_turno_aunque_el_proceso_siga(tmp_path, monkeypatch):
    """El CLI real se queda vivo tras el `result` esperando otro turno: el nuestro acaba ahí (medido 15-11)."""
    c, _ = cerebro(tmp_path, monkeypatch, timeout=2.0)
    guion(tmp_path, [*deltas(CORTA), {"type": "result", "is_error": False, "num_turns": 1}], monkeypatch)
    monkeypatch.setenv("NOVA_CLI_SIGUE", "1")

    async def main():
        try:
            return await _frases(c)
        finally:
            await asyncio.sleep(0.2)  # idem: el transporte se finaliza con el loop vivo

    assert asyncio.run(main()) == [CORTA.strip()]


def test_la_linea_de_mando_cierra_lo_que_no_debe_haber(tmp_path):
    c = cli.CerebroCLI(None, "daniel", "", lambda *a, **kw: None,
                       mcp={"mcpServers": {}}, permitidas=("mcp__guardia__recall", "mcp__guardia__jira_get_issue"))
    cmd = c.comando("/tmp/mcp.json", "Eres Nova.")
    # una bandera por herramienta: con la lista por comas el CLI no quita ninguna (medido 15-11)
    assert cmd.count("--disallowedTools") == len(cli.PROHIBIDAS)
    assert cmd.count("--allowedTools") == 2
    assert "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"  # lo que preguntase, denegado: el gate es el guard
    assert cmd[cmd.index("--system-prompt") + 1] == "Eres Nova."
    assert "--model" not in cmd  # con un nombre que no sea de Anthropic el CLI lo rechaza (medido)


def test_el_modelo_y_la_puerta_van_por_env():
    e = cli.entorno()
    assert e["ANTHROPIC_MODEL"] == "qwen38-flash-next" == e["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
    assert e["ANTHROPIC_BASE_URL"] == cli.base_url() and not e["ANTHROPIC_BASE_URL"].endswith("/v1/chat/completions")

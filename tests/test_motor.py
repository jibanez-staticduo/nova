"""El motor con un cerebro falso: turnos, interrupción, asentimientos y contrato, sin red."""
import asyncio
import json
import time

import numpy as np

from nova.contrato import ENTRA, SALE, comprobar_hola
from nova import motor
from nova.motor import Persona, Sesion, turnos

VOZ = (0.2 * np.sin(np.arange(48000) * 2 * np.pi * 220 / 48000) * 32767).astype(np.int16)  # 1 s de tono a 48 kHz
SILENCIO = np.zeros(48000, np.int16)


class Falso:
    turnos = "engine"

    def __init__(self, oye):
        self.oye, self.pedidas, self.mensajes = list(oye), [], []

    async def transcribir(self, pcm):
        return self.oye.pop(0) if self.oye else ""

    async def hablar(self, texto):
        return np.zeros(int(24000 * (0.1 if texto.startswith("Hola") else 2.0)), np.float32)  # 2 s de respuesta

    async def frases(self, mensajes):
        self.pedidas.append(mensajes[-1]["content"])
        self.mensajes.append(mensajes)
        yield "Diez mil sesenta y tres."


def sesion(tipo="reunion"):
    s = Sesion(id="t", tipo=tipo, t0=time.monotonic())
    s.salida, s.ordenes = [], []

    async def b(x):
        s.salida.append(x)

    async def t(x):
        s.ordenes.append(json.loads(x)["cmd"])
    s.enviar_bytes, s.enviar_texto = b, t
    return s


async def hablar_al_motor(s, *trozos):
    for a in trozos:
        for i in range(0, len(a), 3840):  # bloques de 40 ms, como llegan del navegador
            s.entrada.put_nowait(a[i:i + 3840].tobytes())
            await asyncio.sleep(0.04)  # a ritmo real: el motor mide el habla en tiempo de reloj


def correr(s, cerebro, guion, dura=6.0):
    async def main():
        t = asyncio.create_task(turnos(s, cerebro, Persona(), time.monotonic() + dura))
        await hablar_al_motor(s, *guion)
        await t
    asyncio.run(main())


def test_contesta_cuando_la_llaman_y_se_presenta_como_ia():
    s, c = sesion(), Falso(["Nova, ¿cuánto es 347 por 29?"])
    correr(s, c, [VOZ, SILENCIO])
    assert c.pedidas == ["Nova, ¿cuánto es 347 por 29?"]
    dichos = [e["texto"] for e in s.eventos if e["evento"] == "dice"]
    assert dichos[0] == Persona().saludo("es") and "inteligencia artificial" in dichos[0]
    assert "Diez mil sesenta y tres." in dichos


def test_no_contesta_si_no_es_para_ella():
    s, c = sesion(), Falso(["Pues yo creo que mañana llueve."])
    correr(s, c, [VOZ, SILENCIO])
    assert c.pedidas == []


def test_en_una_llamada_no_hace_falta_el_nombre():
    s, c = sesion("llamada"), Falso(["¿A qué hora abrís mañana?"])
    correr(s, c, [SILENCIO[:48000], VOZ, SILENCIO])  # 1 s de margen: el saludo ocupa el arranque (ECO_S)
    assert c.pedidas == ["¿A qué hora abrís mañana?"]


def test_una_llamada_sin_audio_se_cuelga_sola(monkeypatch):
    """INFRA-1225: una llamada abierta y en silencio cuesta dinero; a los 30 s (aquí 1 s) cuelga y termina."""
    monkeypatch.setattr(motor, "SILENCIO_LLAMADA_S", 1.0)
    s = sesion("llamada")
    correr(s, Falso([]), [SILENCIO], dura=6.0)
    assert "colgar" in s.ordenes
    assert any(e["evento"] == "silencio" for e in s.eventos)


def test_un_aja_no_la_corta_y_una_voz_larga_si():
    s, c = sesion(), Falso(["Nova, ¿cuánto es 347 por 29?", "Ajá."])
    corto = VOZ[:int(48000 * 0.3)]
    correr(s, c, [VOZ, SILENCIO[:28800], corto, SILENCIO])  # «ajá» de 300 ms mientras responde
    assert "callar" not in s.ordenes
    assert any(e["evento"] == "asentimiento" for e in s.eventos)
    s, c = sesion(), Falso(["Nova, ¿cuánto es 347 por 29?", "Espera, espera."])
    correr(s, c, [VOZ, SILENCIO[:28800], VOZ, SILENCIO])  # 1 s de voz encima
    assert "callar" in s.ordenes


def test_hola_exige_el_formato_del_alambre():
    ok = {"evento": "hola", "tipo": "llamada", "audio_in": ENTRA, "audio_out": SALE}
    assert comprobar_hola(ok) is None
    assert comprobar_hola({**ok, "audio_in": {**ENTRA, "rate": 8000}})
    assert comprobar_hola({**ok, "tipo": "fax"})
    assert comprobar_hola({"evento": "conectado"})


def test_el_contexto_es_la_reunion_entera_y_solo_crece_por_el_final():
    s, c = sesion(), Falso(["Pues yo creo que mañana llueve.", "Nova, ¿qué tiempo hará?", "Nova, ¿y pasado?"])
    correr(s, c, [VOZ, SILENCIO, VOZ, SILENCIO, SILENCIO, SILENCIO, VOZ, SILENCIO], dura=12)
    primera, segunda = c.mensajes
    assert [m["content"] for m in primera[1:]] == ["Pues yo creo que mañana llueve.", "Nova, ¿qué tiempo hará?"]
    assert segunda[:len(primera)] == primera  # mismo prefijo: la caché de prompt lo reutiliza
    assert [m["role"] for m in segunda[len(primera):]] == ["assistant", "user"]


class Rompe(Falso):
    """Cerebro que se queda mudo: con un banco cargado (C1) no hay red de Alibaba y el residente puede no dar el primer token."""

    def __init__(self, oye, dichas=()):
        super().__init__(oye)
        self.dichas = list(dichas)

    async def frases(self, mensajes):
        self.pedidas.append(mensajes[-1]["content"])
        for f in self.dichas:
            yield f
        raise RuntimeError("ni el residente ni Alibaba contestan (largo)")


def test_si_el_cerebro_se_queda_mudo_nova_avisa_y_sigue_viva():
    s, c = sesion(), Rompe(["Nova, ¿cuánto es 347 por 29?"])
    correr(s, c, [VOZ, SILENCIO])  # sin el arreglo esto sube hasta turnos y mata la sesión entera
    assert any(e["evento"] == "fallo_cerebro" for e in s.eventos)
    assert any("no puedo contestar" in e["texto"] for e in s.eventos if e["evento"] == "dice")
    # y lo dicho antes del corte no se pierde: queda en la historia del siguiente turno
    s, c = sesion(), Rompe(["Nova, ¿cuánto es 347 por 29?", "Nova, ¿y ahora?"], ["Tres mil"])
    correr(s, c, [VOZ, SILENCIO, VOZ, SILENCIO], dura=8)
    assert "Tres mil" in [e["texto"] for e in s.eventos if e["evento"] == "dice"]


class ConEscritura(Falso):
    """El cerebro del modo agente (INFRA-1382): antes de escribir pregunta en voz alta al motor."""

    def __init__(self, oye, s, presupuesto=1.0):
        super().__init__(oye)
        self.s, self.presupuesto, self.respuestas = s, presupuesto, []

    async def hablar(self, texto):  # el anuncio es una frase dicha (1,5 s), no un párrafo; lo demás, como Falso
        d = 0.1 if texto.startswith("Hola") else (1.5 if texto.startswith("Voy a") else 2.0)
        return np.zeros(int(24000 * d), np.float32)

    async def frases(self, mensajes):
        self.pedidas.append(mensajes[-1]["content"])
        r = await self.s.confirmar("añadir un comentario al ticket 7", self.presupuesto)
        self.respuestas.append(r)
        yield "Escrito." if r == "si" else "Entendido, no lo hago."


def _respuesta(s):
    return [e for e in s.eventos if e["evento"] == "escritura_respuesta"][0]


def test_escribe_solo_tras_el_si_hablado():
    s = sesion()
    c = ConEscritura(["Nova, apunta en el ticket 7 que va hecho", "Sí"], s, presupuesto=3.5)
    correr(s, c, [VOZ, SILENCIO, SILENCIO, SILENCIO, VOZ, SILENCIO], dura=9.5)  # el «sí», acabado el anuncio
    assert c.respuestas == ["si"]
    assert _respuesta(s)["respuesta"] == "si"
    assert "Escrito." in [e["texto"] for e in s.eventos if e["evento"] == "dice"]
    # lo que se pidió y lo que se anunció quedan apuntados con su resumen, no con lo que dijo el modelo
    pide = [e for e in s.eventos if e["evento"] == "escritura_pide"][0]
    assert pide["resumen"] == "añadir un comentario al ticket 7"


def test_un_no_deniega_y_la_frase_sigue_su_curso():
    s = sesion()
    c = ConEscritura(["Nova, apunta en el ticket 7 que va hecho", "No, déjalo"], s, presupuesto=3.5)
    correr(s, c, [VOZ, SILENCIO, SILENCIO, SILENCIO, VOZ, SILENCIO], dura=13.0)
    assert c.respuestas == ["no"]
    assert _respuesta(s)["respuesta"] == "no"
    assert "Escrito." not in [e["texto"] for e in s.eventos if e["evento"] == "dice"]
    # la frase quedó oída y apuntada; si la dijo por encima sin llamarla, la descarta la regla de turno de hoy
    assert any(e["evento"] == "oye" and e["texto"] == "No, déjalo" for e in s.eventos)


def test_sin_respuesta_en_el_presupuesto_no_escribe():
    s = sesion()
    c = ConEscritura(["Nova, apunta en el ticket 7 que va hecho"], s)
    correr(s, c, [VOZ, SILENCIO], dura=6.0)  # nadie dice nada
    assert c.respuestas == ["silencio"] and _respuesta(s)["respuesta"] == "silencio"


def test_hablar_por_encima_del_anuncio_no_la_corta_y_decide_lo_que_se_oye():
    """C7: con el hueco abierto la voz no corta a Nova. Cortarla haría que interrumpir equivaliera a denegar, y un
    «sí» dicho despacio se habría cortado a sí mismo (era el fallo que predecía el architect)."""
    s = sesion()
    c = ConEscritura(["Nova, apunta en el ticket 7 que va hecho", "Sí"], s, presupuesto=3.5)
    correr(s, c, [VOZ, SILENCIO, VOZ, SILENCIO], dura=9.0)  # 1 s de voz encima del anuncio: no la corta
    assert "callar" not in s.ordenes
    assert c.respuestas == ["si"] and _respuesta(s)["respuesta"] == "si"


def test_el_si_dicho_mientras_anuncia_no_se_toma_por_asentimiento():
    """El gate no funcionaba con `motor.turnos` tal como está: «sí» casa con ASENTIMIENTO y, mientras ella habla,
    se descartaba. El hueco se intercepta antes (INFRA-1382, hallazgo 3 del architect)."""
    s = sesion()
    c = ConEscritura(["Nova, apunta en el ticket 7 que va hecho", "Sí"], s)
    corto = VOZ[:int(48000 * 0.3)]  # 300 ms: dice «sí» sin activar el corte por voz (CORTE = 640 ms)
    correr(s, c, [VOZ, SILENCIO, corto, SILENCIO], dura=8.0)
    assert any(e["evento"] == "oye" and e["mientras_habla"] for e in s.eventos)  # dicho sobre el anuncio
    assert c.respuestas == ["si"] and "Escrito." in [e["texto"] for e in s.eventos if e["evento"] == "dice"]


def test_un_cerebro_sin_motor_no_puede_escribir():
    """`Sesion.confirmar` sin `turnos()` delante se deniega: fail-closed (C2)."""
    import asyncio

    async def main():
        s = sesion()
        assert await s.confirmar("borrar el ticket 7") == "no"
        assert [e for e in s.eventos if e["evento"] == "escritura_bloqueada"][0]["motivo"] == "sin_motor"
    asyncio.run(main())


def test_en_una_llamada_el_eco_no_es_un_turno():
    """Su propia voz vuelve por el micro mientras habla: en una llamada eso no se transcribe ni se contesta (20-11)."""
    s, c = sesion("llamada"), Falso(["¿A qué hora abrís mañana?"])
    # 1 s de margen por el saludo, pregunta, y su respuesta oyéndose a sí misma
    correr(s, c, [SILENCIO[:48000], VOZ, SILENCIO[:28800], VOZ, SILENCIO])
    oye = [e for e in s.eventos if e["evento"] == "oye"]
    assert [e["texto"] for e in oye] == ["¿A qué hora abrís mañana?"]


def test_en_una_llamada_la_voz_encima_no_la_corta():
    """El eco de su propia voz vuelve por el micro del móvil; en una llamada no hay barge-in (medido 20-11)."""
    s, c = sesion("llamada"), Falso(["¿A qué hora abrís mañana?"])
    correr(s, c, [VOZ, SILENCIO[:28800], VOZ, SILENCIO])  # 1 s de voz encima de su respuesta
    assert "callar" not in s.ordenes

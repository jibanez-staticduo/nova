"""Motor de turnos: una sesión (reunión o llamada) con su cerebro. No sabe de qué plataforma viene el audio.

Entra PCM int16 48 kHz del adaptador, sale float32 24 kHz (contrato v1.1). Con un cerebro `turnos="engine"`:
VAD por energía (480 ms de silencio = fin de frase, transcripción adelantada a 240 ms), disparador por nombre y
seguimiento de 8 s, interrupción a 640 ms de voz encima o con «para/espera», asentimientos ignorados, respuesta
frase a frase en streaming. Guardarraíles de sesión: primera frase «soy una inteligencia artificial» (AI Act
art. 50), TTL y, en llamadas, cuelgue a los 30 s sin audio.
"""
import asyncio
import collections
import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field

import numpy as np
import scipy.signal

from .contrato import SALE

SR, FRAME = SALE["rate"], 1920  # FRAME = 80 ms a 24 kHz
ASENTIMIENTO = re.compile(r"^\W*(a+j[aá]+|m+h?m+|s[ií]+|vale|ok(ay)?|claro|ya|bien|exacto|ah+|eh+|uh+|ahem|ejem|hm+)"
                          r"(\W+(s[ií]|vale|claro|ya))*\W*$", re.I)
PARADA = re.compile(r"\b(para|espera|calla|stop|un momento|un segundo|perdona)\b", re.I)
# El «sí» del hueco de confirmación (INFRA-1382 C2) es su propio matcher, no ASENTIMIENTO: «sí» está ahí y durante el
# anuncio se lo comería. Solo estas palabras autorizan; lo demás —un «no», un «ahora no», otra pregunta— deniega.
SI = re.compile(r"^\W*(s[ií]|vale|ok|dale|adelante|afirmativo|por\s+supuesto)\W*$", re.I)
CONFIRMA_S = float(os.environ.get("NOVA_CONFIRMA_S", "12"))  # lo que se espera el «sí» tras acabar el anuncio
SEGUIMIENTO_S = 8.0     # tras hablar Nova, la siguiente frase va para ella aunque no diga su nombre
FIN_FRASE, PRE_ASR = 6, 3   # 480 ms de silencio = fin de frase; a los 240 ms ya se empieza a transcribir
CORTE = 8               # 640 ms de voz en la frase mientras habla = interrupción (un «ajá» dura menos);
                        # se suman aunque haya pausas: «espera, espera» no es voz seguida
UMBRAL = 0.01           # RMS de un bloque de 80 ms para contar como voz
SILENCIO_LLAMADA_S = 30.0
# En una llamada el altavoz del móvil devuelve su propia voz al micro: sin cancelación de eco (la del PulseAudio
# colgaba), lo que entra mientras habla es ella. Se mide 0,6 s de cola; sin esto se contesta a sí misma (medido 20-11).
ECO_S = 0.6


# Reglas que valen para cualquier soul: las de la voz (lo que dice se lee en voz alta)
# y la de la ley: ningún soul puede hacerla pasar por persona (AI Act art. 50; security, INFRA-1250)
VOZ_ALTA = (" Lo que digas se lee en voz alta: sin listas, sin markdown ni emojis, y los números como se dicen."
            " Si te preguntan si eres una persona, di siempre que eres una inteligencia artificial.")


@dataclass
class Persona:
    """Un perfil de Nova. Los de verdad vienen del ConfigMap `nova-perfiles` (`nova/perfiles.py`); estos valores
    por defecto son los del perfil `nova` y los usan los tests."""
    nombre: str = "Nova"  # cómo se llama, se presenta en Meet y la palabra que la activa
    voz: str = "daniel"   # Dani, 10-11
    idioma: str = "es"    # con el que empieza; después contesta en el que le hablen
    soul: str = ("Eres Nova, una asistente en una reunión. Contesta en una o dos frases cortas. Si te piden más, "
                 "resume en esas frases sin explicar por qué.")
    # por idioma: la primera frase dice que es una inteligencia artificial (AI Act art. 50)
    presentacion: dict = field(default_factory=lambda: {
        "es": "Hola, soy Nova, una inteligencia artificial.", "en": "Hi, I'm Nova, an artificial intelligence.",
        "ru": "Здравствуйте, я Нова, искусственный интеллект."})
    # otras formas de oír el nombre, solo al principio de la frase (whisper oye a veces «Nova» como «No va»)
    alias: tuple = ("no va",)
    contexto_asr: str = ""  # pista para whisper; vacío = «Reunión con <nombre>, la asistente.»
    modelo: str = ""        # el del cerebro rápido (uno de cerebros.ELEGIBLES); vacío = la carrera por defecto

    def llamada(self) -> re.Pattern:
        alias = "".join(rf"|^\W*{re.escape(a)}\b" for a in self.alias)
        return re.compile(rf"\b{re.escape(self.nombre)}\b{alias}", re.I)

    def saludo(self, idioma: str) -> str:
        return self.presentacion.get(idioma) or self.presentacion.get(self.idioma, "")


@dataclass
class Sesion:
    """Lo que el motor sabe de una sesión: cómo mandar audio y órdenes al adaptador, y su registro de eventos."""
    id: str
    tipo: str = "reunion"
    enviar_bytes: object = None   # async (bytes) -> None
    enviar_texto: object = None   # async (str) -> None
    eventos: list = field(default_factory=list)
    entrada: asyncio.Queue = field(default_factory=asyncio.Queue)
    t0: float | None = None

    def ahora(self):
        return round(time.monotonic() - self.t0, 2) if self.t0 else 0.0

    def ev(self, k, **kw):
        e = {"evento": k, "t": self.ahora(), **kw}
        self.eventos.append(e)
        print(self.id, json.dumps(e, ensure_ascii=False), flush=True)

    async def hablar(self, pcm24: np.ndarray) -> float:
        await self.enviar_bytes(np.ascontiguousarray(pcm24, np.float32).tobytes())
        return len(pcm24) / SR

    async def orden(self, cmd: str, **kw):
        await self.enviar_texto(json.dumps({"cmd": cmd, **kw}))

    async def confirmar(self, resumen: str, presupuesto_s: float = CONFIRMA_S) -> str:
        """Pide consentimiento hablado para una escritura. Lo instala `turnos()`: sin el motor delante no hay a quién
        preguntar, y un cerebro que llama a una sesión sin motor se deniega (fail-closed, INFRA-1382 C2)."""
        self.ev("escritura_bloqueada", motivo="sin_motor", resumen=resumen)
        return "no"


def a24k(pcm48_i16: bytes) -> np.ndarray:
    pcm = np.frombuffer(pcm48_i16, np.int16).astype(np.float32) / 32767
    return scipy.signal.resample_poly(pcm, 1, 2).astype(np.float32)


async def turnos(s: Sesion, cerebro, persona: Persona, fin: float):
    """Bucle de una sesión hasta `fin` (monotonic) o hasta que el adaptador se va (None en la cola)."""
    llamada = persona.llamada()
    # Todo lo que se oye y lo que ella dice, la reunión entera (Dani, 10-11). Solo crece por el final, así el prefijo
    # de cada petición es el de la anterior y la caché de prompt (vLLM, Alibaba, Haiku) se lo ahorra.
    # shortcut: sin recorte; una sesión dura como mucho TTL_MAX y cabe en el contexto de los tres modelos. Si una
    # reunión no cabe, resumir lo viejo en un mensaje fijo.
    historia = []
    sistema = {"role": "system", "content": persona.soul + VOZ_ALTA}

    def tras(m):  # la posición justo detrás de `m`; por identidad: dos frases iguales son dos mensajes
        return next(k for k, x in enumerate(historia) if x is m) + 1
    st = {"tarea": None, "habla_hasta": 0.0, "ultimo_fin": -99.0, "interrumpida": False, "habla_al_empezar": False,
          "ultima_voz": time.monotonic()}
    conf = {"fut": None, "desde": 0.0}  # el hueco de confirmación hablada (INFRA-1382 C2); a la vez solo puede haber uno

    def resuelve_conf(respuesta):
        """Cierra el hueco con su respuesta y lo apunta. Quien lo cierra decide; si no hay hueco, no hay evento."""
        if conf["fut"] is None:
            return
        conf["fut"].set_result(respuesta)
        conf["fut"] = None
        s.ev("escritura_respuesta", respuesta=respuesta, espero_s=round(s.ahora() - conf["desde"], 2))

    def ocupada():
        return (st["tarea"] is not None and not st["tarea"].done()) or s.ahora() < st["habla_hasta"]

    async def callar(motivo):
        if st["tarea"] is not None and not st["tarea"].done():
            st["tarea"].cancel()
        await s.orden("callar")
        st["habla_hasta"] = s.ahora()
        st["interrumpida"] = True
        s.ev("callada", motivo=motivo)

    async def decir(frase):
        a = await cerebro.hablar(frase)
        ahora = s.ahora()
        dur = await s.hablar(a)
        st["habla_hasta"] = max(ahora, st["habla_hasta"]) + dur
        s.ev("dice", texto=frase, dura_s=round(dur, 2))
        return ahora

    async def confirmar(resumen, presupuesto_s=CONFIRMA_S):
        """Lo único que un cerebro puede pedir al motor además de hablar: anunciar una escritura y esperar el «sí».
        El CLI no oye el micro, así que la pregunta la hace y la escucha el motor (INFRA-1382 C2)."""
        conf["fut"], conf["desde"] = asyncio.get_running_loop().create_future(), 0.0
        s.ev("escritura_pide", resumen=resumen)
        await decir(f"Voy a {resumen}. ¿Que sí?")
        conf["desde"] = s.ahora()
        espera = max(0.0, st["habla_hasta"] + presupuesto_s - conf["desde"])  # la cuenta empieza al acabar el anuncio
        s.ev("escritura_anuncia", espera_s=round(espera, 2))
        try:
            return await asyncio.wait_for(conf["fut"], timeout=espera)
        except asyncio.TimeoutError:
            # `wait_for` ya canceló la future: no se le puede poner resultado, solo se apunta y se cierra el hueco.
            conf["fut"] = None
            s.ev("escritura_respuesta", respuesta="silencio", espero_s=round(s.ahora() - conf["desde"], 2))
            return "silencio"  # sin respuesta no se escribe, y no se reintenta (fail closed)

    s.confirmar = confirmar  # el cerebro la llama por la sesión: s.confirmar(resumen, presupuesto)

    async def responder(pregunta, t_fin):
        dicho = []
        try:
            async with contextlib.aclosing(cerebro.frases([sistema, *historia[:tras(pregunta)]])) as frases:
                async for frase in frases:
                    ahora = await decir(frase)
                    if not dicho:
                        s.ev("empieza_a_hablar", desde_fin_pregunta_s=round(ahora - t_fin, 2))
                    dicho.append(frase)
        except RuntimeError as e:  # INFRA-1245: con banco cargado (C1) no hay red de Alibaba; si el residente no da
            # el primer token, la sesión no muere con el turno: Nova lo dice y sigue escuchando.
            s.ev("fallo_cerebro", motivo=str(e)[:120])
            dicho.append("Ahora mismo no puedo contestar, vuelve a preguntarme en un momento.")
            await decir(dicho[-1])
        finally:  # interrumpida o no, lo que llegó a decir queda tras la pregunta (lo oído mientras, después)
            if dicho:
                historia.insert(tras(pregunta), {"role": "assistant", "content": " ".join(dicho)})
            st["ultimo_fin"] = st["habla_hasta"]

    async def frase_terminada(pre, t_fin, mientras_habla):
        txt = await pre
        s.ev("oye", texto=txt, asr_s=round(s.ahora() - t_fin, 2), mientras_habla=mientras_habla)
        if not txt:
            return
        if conf["fut"] is not None:  # hueco abierto: la frase es la respuesta al gate, antes de lo de mientras_habla,
            # que con «sí» la habría tomado por asentimiento y la habría tirado (y con ella la escritura).
            if SI.match(txt):
                resuelve_conf("si")
                return  # el «sí» es el consentimiento, no una pregunta
            resuelve_conf("no")  # un «no» o cualquier otra cosa: denegada, y la frase sigue su curso de turno
        pregunta = {"role": "user", "content": txt}
        historia.append(pregunta)
        if mientras_habla:
            if ASENTIMIENTO.match(txt):
                s.ev("asentimiento", texto=txt)
                return
            if not (PARADA.search(txt) or llamada.search(txt)):
                return  # otra persona dice algo corto: sigue hablando
            await callar("parada")
            if PARADA.search(txt) and len(txt.split()) <= 3:
                return  # «para», «espera»: solo calla
        # en una llamada no hace falta el nombre: al teléfono solo está ella
        dirigida = (s.tipo == "llamada" or st["interrumpida"] or llamada.search(txt)
                    or s.ahora() - st["ultimo_fin"] < SEGUIMIENTO_S)
        st["interrumpida"] = False
        if not dirigida:
            return
        if ocupada():
            await callar("pregunta_nueva")
        st["tarea"] = asyncio.create_task(responder(pregunta, t_fin))

    st["tarea"] = asyncio.create_task(decir(persona.saludo(getattr(cerebro, "idioma", persona.idioma))))
    resto, frase, silencio, voz_frase, pre = np.zeros(0, np.float32), [], 0, 0, None
    previo = collections.deque(maxlen=4)  # 320 ms antes del arranque: sin ellos whisper perdía el «Nova» inicial
    while time.monotonic() < fin:
        if s.tipo == "llamada" and time.monotonic() - st["ultima_voz"] > SILENCIO_LLAMADA_S and not ocupada():
            s.ev("silencio", s=SILENCIO_LLAMADA_S)
            await s.orden("colgar")
            break
        try:
            pcm = await asyncio.wait_for(s.entrada.get(), timeout=1)
        except asyncio.TimeoutError:
            continue
        if pcm is None:
            break
        resto = np.concatenate([resto, a24k(pcm)])
        while len(resto) >= FRAME:
            f, resto = resto[:FRAME], resto[FRAME:]
            if s.tipo == "llamada" and not frase and st["habla_hasta"] and s.ahora() < st["habla_hasta"] + ECO_S:
                previo.append(f)  # media dúplex: mientras ella habla, el micro de la llamada es su eco, no nadie
                continue
            if np.sqrt(np.mean(f ** 2)) > UMBRAL:
                st["ultima_voz"] = time.monotonic()
                if not frase:
                    frase.extend(previo)
                    st["habla_al_empezar"] = ocupada()
                frase.append(f)
                silencio, pre = 0, None  # vuelve a hablar: lo transcrito por adelantado no vale
                voz_frase += 1
                if voz_frase == CORTE and ocupada() and conf["fut"] is None and s.tipo != "llamada":
                    # Con el hueco abierto la voz NO la corta: lo que se oye es la respuesta del gate (C7). Cortarla
                    # haría que interrumpir equivaliera a denegar — y un «sí» dicho despacio se cortaba a sí mismo.
                    # En una llamada tampoco: el eco de su propia voz vuelve por el micro del móvil y la cortaba al
                    # primer segundo (medido 20-11: RMS 0,57 en la entrada mientras hablaba, `dice` → `callada` 0,4 s).
                    await callar("interrupcion")
            elif frase:
                frase.append(f)
                silencio += 1
                if silencio == PRE_ASR:
                    pre = asyncio.create_task(cerebro.transcribir(np.concatenate(frase)))
                elif silencio == FIN_FRASE:
                    t_fin = s.ahora() - FIN_FRASE * FRAME / SR
                    asyncio.create_task(frase_terminada(pre, t_fin, st["habla_al_empezar"] and ocupada()))
                    frase, pre, voz_frase = [], None, 0
            previo.append(f)
    if st["tarea"] is not None:
        st["tarea"].cancel()

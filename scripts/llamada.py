"""Llamada virtual: un teléfono falso hace de interlocutor. Sin Bluetooth, sin móvil y sin manos de nadie.

Se sienta en el sitio del adaptador del x86 (`/ws/telefono`, con su token), pide una sesión de llamada al control,
recibe `{cmd: llamar}` —el número no se marca: el teléfono es este script— y abre `/ws/<sid>` como si fuera el móvil.
Desde ahí manda el guion con la voz del TTS del clúster, puede mezclar el eco de la propia Nova y graba lo que ella
dice. Al final lee los eventos de la sesión y lo transcribe todo: eso es el veredicto.

El adaptador de verdad tiene que estar parado: solo hay un sitio en `/ws/telefono` y este script se lo queda. Lo
para y lo vuelve a arrancar él mismo por ssh (`--ssh-host`, o `--no-parar-adaptador` si ya lo paraste tú).

uso:  export NOVA_TELEFONO_TOKEN=$(kubectl -n nova get secret ... )
      kubectl -n nova port-forward svc/nova 8080 &
      python scripts/llamada.py --eco 0.4
      python scripts/llamada.py --guion "5:¿Qué es una videollamada?|15:¿Cuál es la capital de Portugal?"

Sale 0 si contesta, oye el guion entero, no se corta con su propio eco y el otro lado la oye.
"""
import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import time
import wave

import aiohttp
import numpy as np

from smoke import transcribir  # el mismo STT del smoke de Meet

URL = os.environ.get("NOVA_URL", "http://127.0.0.1:8080")  # port-forward: la NetworkPolicy cierra 8080 al clúster
TTS_URL = os.environ.get("NOVA_TTS_URL", "http://omnivoice-tts.llm.svc.cluster.local:8000/v1/audio/speech")
TOKEN = os.environ.get("NOVA_TELEFONO_TOKEN", "")
# el contrato v1.1: entra int16 48 kHz, sale float32 24 kHz
HOLA = {"evento": "hola", "tipo": "llamada",
        "audio_in": {"codec": "pcm_s16le", "rate": 48000, "channels": 1},
        "audio_out": {"codec": "pcm_f32le", "rate": 24000, "channels": 1}}
BLOQUE = 1920  # 40 ms a 48 kHz, lo mismo que manda el adaptador del x86
GUION = "8:¿Qué es una videollamada?|18:¿Cuánto es trescientos cuarenta y siete por veintinueve?|30:¿Cuál es la capital de Portugal?"


def wav(a: np.ndarray, rate=24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


def leer_wav(b: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(b)) as w:
        ancho, a = w.getsampwidth(), w.readframes(w.getnframes())
    if ancho == 2:
        return np.frombuffer(a, np.int16).astype(np.float32) / 32767
    return np.frombuffer(a, np.float32).copy()


def a48(a: np.ndarray) -> np.ndarray:
    """24 kHz → 48 kHz. Interpolación lineal: es el eco de una prueba, no un conversor que vaya a producción."""
    return np.interp(np.arange(len(a) * 2) / 2, np.arange(len(a)), a).astype(np.float32) if len(a) else a


async def tts(http: aiohttp.ClientSession, texto: str, voz: str) -> np.ndarray:
    async with http.post(TTS_URL, json={"input": texto, "voice": voz, "language": "es",
                                        "response_format": "wav"}) as r:
        r.raise_for_status()
        return leer_wav(await r.read())


async def adaptador(host: str | None, accion: str):
    if not host:
        return
    print(accion, "adaptador en", host, flush=True)
    await asyncio.create_subprocess_exec("ssh", "-o", "BatchMode=yes", host,
                                         f"systemctl --user {accion} nova-telefono")


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default=URL)
    p.add_argument("--guion", default=GUION, help="t:texto|t:texto (segundos desde que contestan)")
    p.add_argument("--espera", default="videollamada,portugal", help="palabras que el motor tiene que haber oído")
    p.add_argument("--eco", type=float, default=0.0, help="ganancia del eco de su propia voz (0,4 = el medido)")
    p.add_argument("--eco-ms", type=float, default=180.0)
    p.add_argument("--voz", default="daniel")
    p.add_argument("--cola", type=float, default=12.0,
                   help="segundos que se queda al teléfono después de la última frase (con herramienta, la respuesta "
                        "tarda ~1 min: 90)")
    p.add_argument("--herramientas", default="ninguno", help="perfil de herramientas de la sesión (PERFILES)")
    p.add_argument("--numero", default="+34600000001", help="el destino de la sesión: no se marca, pero debe estar "
                                                            "en NOVA_NUMEROS_PERMITIDOS")
    p.add_argument("--salida", default="/tmp/llamada-virtual.wav")
    p.add_argument("--ssh-host", default="x86", help="dónde vive el adaptador (vacío = no tocarlo)")
    p.add_argument("--no-parar-adaptador", action="store_true")
    a = p.parse_args()
    assert TOKEN, "falta NOVA_TELEFONO_TOKEN"
    frases = [(float(t), txt.strip()) for t, txt in (x.split(":", 1) for x in a.guion.split("|"))]
    espera = [x.strip().lower() for x in a.espera.split(",") if x.strip()]

    await adaptador(None if a.no_parar_adaptador else a.ssh_host, "stop")
    oido, sid = [], None
    try:
        async with aiohttp.ClientSession() as http:
            tel = await http.ws_connect(f"{a.url}/ws/telefono", headers={"Authorization": f"Bearer {TOKEN}"})
            r = await http.post(f"{a.url}/sesiones", json={"tipo": "llamada", "destino": a.numero, "persona": "nova",
                                                           "herramientas": a.herramientas, "ttl_s": 600})
            assert r.status == 201, f"POST /sesiones {r.status}: {await r.text()}"
            sid = (await r.json())["id"]
            orden = json.loads((await tel.receive()).data)
            assert orden.get("cmd") == "llamar" and orden["sesion"] == sid, orden
            print("el control pide marcar", orden["numero"], "→ lo hago yo, sin radio", flush=True)

            ws = await http.ws_connect(f"{a.url}/ws/{sid}", max_msg_size=0)
            await ws.send_str(json.dumps(HOLA))
            # el TTS va ANTES de arrancar el reloj: sintetizar tarda segundos y, si el reloj ya corre, el eco se
            # mezcla desfasado y la prueba mide una llamada que no existe (medido 20-11)
            audios = [(t, txt, await tts(http, txt, a.voz)) for t, txt in frases]
            duro = max(t + len(x) / 24000 for t, _, x in audios) + a.cola
            pista = np.zeros(int(duro * 48000) + BLOQUE, np.float32)
            for t, _, x in audios:
                i = int(t * 48000)
                pista[i:i + len(x) * 2] += a48(x)
            recibido = np.zeros(int(duro * 24000) + 24000, np.float32)  # su voz, por el reloj de envío (para el eco)

            # cuándo habla el humano, en el reloj del motor: separa su interrupción legítima de un corte por eco
            habla = [(t, t + len(x) / 24000) for t, _, x in audios]
            eco_nivel = []

            async def escuchar():
                async for m in ws:
                    if m.type == aiohttp.WSMsgType.BINARY:
                        x = np.frombuffer(m.data, np.float32)
                        oido.append(x)
                        i = int((time.monotonic() - t0) * 24000)
                        if i + len(x) <= len(recibido):
                            recibido[i:i + len(x)] = x

            t0 = time.monotonic()
            await ws.send_str(json.dumps({"evento": "llamada", "estado": "contestada"}))  # arranca el motor (t0)
            tarea = asyncio.create_task(escuchar())
            pos = 0
            while pos < len(pista) - BLOQUE:
                espera_s = t0 + pos / 48000 - time.monotonic()
                if espera_s > 0:
                    await asyncio.sleep(espera_s)
                trozo = pista[pos:pos + BLOQUE].copy()
                if a.eco:  # el altavoz del móvil devuelve lo que ella dice, tarde y bajo: eso es lo que la cortaba
                    d = int(a.eco_ms * 48)
                    j, n = max(0, pos - d), BLOQUE // 2
                    if j // 2 + n <= len(recibido):
                        e = a.eco * a48(recibido[j // 2:j // 2 + n])
                        trozo += e
                        eco_nivel.append(float(np.abs(e).mean()))  # que se vea que el eco iba de verdad
                await ws.send_bytes((np.clip(trozo, -1, 1) * 32767).astype(np.int16).tobytes())
                pos += BLOQUE
            await ws.send_str(json.dumps({"evento": "llamada", "estado": "colgada"}))
            await asyncio.sleep(3)  # que el control cierre la sesión antes de leerla
            tarea.cancel()

            async with http.get(f"{a.url}/sesiones/{sid}/estado") as r:
                eventos = (await r.json())["eventos"]
    finally:
        await adaptador(None if a.no_parar_adaptador else a.ssh_host, "start")

    audio = np.concatenate(oido) if oido else np.zeros(0, np.float32)
    with open(a.salida, "wb") as f:
        f.write(wav(audio))
    oyo_el_otro_lado = transcribir(wav(audio)).lower() if len(audio) else ""
    dice = [e for e in eventos if e["evento"] == "dice"]
    oye = " ".join(e.get("texto", "") for e in eventos if e["evento"] == "oye").lower()
    # una interrupción con el humano callado es ella cortándose con su propio eco; con el humano hablando, es barge-in
    calladas = [{"t": e["t"], "motivo": e.get("motivo"),
                 "hablaba_el_humano": any(i - 0.5 <= e["t"] <= f + 0.5 for i, f in habla)}
                for e in eventos if e["evento"] == "callada"]
    latencias = [e["desde_fin_pregunta_s"] for e in eventos if e["evento"] == "empieza_a_hablar"]
    veredicto = {
        "sesion": sid,
        "se_presenta": any("inteligencia artificial" in e.get("texto", "") for e in dice),
        "dice": [e["texto"] for e in dice],
        "oyo_el_guion": [w for w in espera if w not in oye],
        "calladas": calladas,
        "se_corto": [e for e in calladas if not e["hablaba_el_humano"]],
        "latencia_s": latencias,
        "el_otro_lado_oyo": oyo_el_otro_lado[:200],
        "audio_s": round(float(np.abs(audio).mean()) if len(audio) else 0.0, 4),
        "eco_medio": round(float(np.mean(eco_nivel)) if eco_nivel else 0.0, 4),
        "salida": a.salida,
    }
    veredicto["visto_bueno"] = (veredicto["se_presenta"] and not veredicto["oyo_el_guion"]
                                and not veredicto["se_corto"] and bool(latencias))
    print(json.dumps(veredicto, ensure_ascii=False, indent=1))
    return 0 if veredicto["visto_bueno"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
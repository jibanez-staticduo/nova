"""Smoke bot contra bot: Nova y un probador en la misma reunión de Meet, N pasadas.

uso: python scripts/smoke.py URL_MEET [N]     (desde el clúster o con NOVA_URL apuntando al servicio)

Requiere el servicio con NOVA_PROBADOR=1: sin esa variable el control rechaza con 400 persona «probador» y «guion».

Por pasada: el probador dice el guion (pregunta, «ajá», interrupción con cálculo, otra pregunta, seguimiento sin
nombre), Nova contesta; se lee el último `rtp` de los dos (bytes que entran y salen, muestras decodificadas) y se
transcribe lo que oyó el probador. Pasa si los dos tienen audio en los dos sentidos y el probador oyó «10.063».
"""
import io
import json
import os
import sys
import time
import urllib.request

NOVA = os.environ.get("NOVA_URL", "http://nova.nova.svc.cluster.local:8080")
STT = os.environ.get("NOVA_STT_URL", "http://stt-turbo.llm.svc.cluster.local:8000/v1/audio/transcriptions")
GUION = [[14, "Nova, ¿qué es una videollamada?"], [24, "Ajá."], [27, "Espera, espera. Nova, ¿cuánto es 347 por 29?"],
         [45, "Nova, ¿cuál es la capital de Portugal?"], [56, "¿Y la de Italia?"]]
DURA = 80


def pedir(metodo, ruta, cuerpo=None):
    r = urllib.request.Request(NOVA + ruta, method=metodo, data=json.dumps(cuerpo).encode() if cuerpo else None,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=60) as x:
        return x.read()


def transcribir(wav: bytes) -> str:
    limite = "nova-smoke"
    cuerpo = io.BytesIO()
    for k, v in (("model", "openai/whisper-large-v3-turbo"), ("language", "es")):
        cuerpo.write(f"--{limite}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    cuerpo.write(f"--{limite}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"o.wav\"\r\n"
                 f"Content-Type: audio/wav\r\n\r\n".encode() + wav + f"\r\n--{limite}--\r\n".encode())
    r = urllib.request.Request(STT, data=cuerpo.getvalue(), headers={"Content-Type": f"multipart/form-data; boundary={limite}"})
    with urllib.request.urlopen(r, timeout=120) as x:
        return json.load(x).get("text", "")


def ultimo_rtp(sid):
    ev = json.loads(pedir("GET", f"/sesiones/{sid}/estado"))["eventos"]
    rtp = [e for e in ev if e["evento"] == "rtp"]
    return ev, (rtp[-1] if rtp else {})


def pasada(url, i):
    nova = json.loads(pedir("POST", "/sesiones", {"tipo": "reunion", "destino": url, "ttl_s": DURA + 60}))["id"]
    time.sleep(8)  # que Nova entre primero: el probador habla a tiempos fijos desde que entra él
    prob = json.loads(pedir("POST", "/sesiones", {"tipo": "reunion", "destino": url, "persona": "probador",
                                                  "guion": GUION, "ttl_s": DURA}))["id"]
    time.sleep(DURA + 25)
    ev_n, rn = ultimo_rtp(nova)
    _, rp = ultimo_rtp(prob)
    oido = transcribir(pedir("GET", f"/sesiones/{prob}/grabacion"))
    for sid in (nova, prob):
        pedir("DELETE", f"/sesiones/{sid}")
    audio = all(r.get("muestras", 0) > 0 and r.get("sale", 0) > 0 for r in (rn, rp))
    ok = audio and "10.063" in oido.replace(" ", "")
    lat = [e["desde_fin_pregunta_s"] for e in ev_n if e["evento"] == "empieza_a_hablar"]
    print(json.dumps({"pasada": i, "ok": ok, "audio_dos_sentidos": audio, "latencias_s": lat,
                      "nova_rtp": {k: rn.get(k) for k in ("entra", "muestras", "sale")},
                      "probador_rtp": {k: rp.get(k) for k in ("entra", "muestras", "sale")},
                      "probador_oyo": oido}, ensure_ascii=False), flush=True)
    return ok


if __name__ == "__main__":
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    buenas = sum(pasada(sys.argv[1], i + 1) for i in range(n))
    print(f"RESUMEN {buenas}/{n} pasadas buenas")
    sys.exit(0 if buenas >= max(1, n * 9 // 10) else 1)

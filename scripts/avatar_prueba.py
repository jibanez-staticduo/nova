#!/usr/bin/env python3
"""Prueba de humo del servicio de avatar (INFRA-1277): una frase de un WAV, como la mandaría el puente.

  python avatar_prueba.py ws://127.0.0.1:8090/ws frase.wav [salida.mp4]

Imprime una línea JSON: carga del modelo, primer fotograma, fps sostenidos y fotogramas por segundo de audio. Con
salida.mp4 escribe además el vídeo con su audio (imageio-ffmpeg, en la imagen del avatar) para mirarlo.
"""
import asyncio
import json
import sys
import time

import aiohttp
import librosa
import numpy as np


async def main(url, wav, salida=None):
    audio, _ = librosa.load(wav, sr=24000)
    pcm = audio.astype("<f4").tobytes()
    async with aiohttp.ClientSession() as http, http.ws_connect(url, max_msg_size=0) as ws:
        t = time.time()
        await ws.send_str(json.dumps({"evento": "hola"}))
        m = await ws.receive()
        if m.type != aiohttp.WSMsgType.TEXT:
            sys.exit(f"el avatar cerró: {m.data} {m.extra}")
        listo = json.loads(m.data)
        await ws.receive()  # la cara en reposo
        r = {"carga_s": listo.get("carga_s"), "hola_s": round(time.time() - t, 1)}
        fotos, t0 = [], time.time()
        await ws.send_bytes(pcm)
        while (m := await ws.receive()).type == aiohttp.WSMsgType.BINARY:
            fotos.append((time.time() - t0, m.data))
        dur = len(audio) / 24000
        n = len(fotos)
        r.update(audio_s=round(dur, 2), fotogramas=n, esperados=int(np.ceil(dur * 25)),
                 primer_fotograma_ms=round(fotos[0][0] * 1000), fps=round((n - 1) / (fotos[-1][0] - fotos[0][0]), 1),
                 retraso_max_ms=round(max(ts * 1000 - 40 * i for i, (ts, _) in enumerate(fotos))))
        print(json.dumps(r))
    if salida:
        import cv2
        import imageio
        w = imageio.get_writer(salida, fps=25, codec="libx264", audio_path=wav, macro_block_size=2)
        for _, jpg in fotos:
            w.append_data(cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)[..., ::-1])
        w.close()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))

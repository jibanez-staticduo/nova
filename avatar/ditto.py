"""Proceso hijo con Ditto TensorRT (INFRA-1277): carga los motores en la GPU, recibe frases y devuelve fotogramas.

Vive en su propio proceso para que matarlo devuelva TODA la VRAM (TensorRT + ORT no la sueltan al borrar objetos):
el servidor lo arranca con la primera reunión y lo mata tras un rato sin uso. Mensajes:
  entrada: bytes = una frase PCM float32 24 kHz mono
  salida: ("listo", carga_s, jpg_reposo) · ("jpg", bytes) por fotograma a 25 fps · ("fin", n) · ("error", texto)
  parar (Event): corta la frase en curso (callar); lo ya generado no se emite.
"""
import math
import os
import sys
import time

RAIZ = os.environ.get("DITTO_RAIZ", "/opt/ditto")
CFG = f"{RAIZ}/checkpoints/ditto_cfg/v0.4_hubert_cfg_trt_online.pkl"
MOTORES = f"{RAIZ}/checkpoints/ditto_trt_Ampere_Plus"
TROZO = (3, 5, 2)  # chunksize del modo online (en fotogramas de 40 ms): contexto, paso, futuro
AJUSTES = {"online_mode": True, "overlap_v2": 70, "sampling_timesteps": 10}  # medidos en el PoC: 27-30 fps


def trabajar(entrada, salida, parar, cara: str):
    try:
        _trabajar(entrada, salida, parar, cara)
    except Exception as e:  # el servidor lo ve, cierra la sesión y la página vuelve al robot
        salida.put(("error", f"{type(e).__name__}: {e}"))


def _trabajar(entrada, salida, parar, cara):
    t0 = time.time()
    sys.path.insert(0, RAIZ)
    import cv2
    import numpy as np
    from scipy.signal import resample_poly
    np.atan2 = getattr(np, "atan2", np.arctan2)  # Ditto usa la API de numpy 2; el torch 2.1 de la imagen exige numpy 1
    import stream_pipeline_online as spo

    emitir = [None]

    class Emisor:  # sustituye al escritor de mp4 de Ditto: cada fotograma RGB sale como JPEG
        def __init__(self, *_a, **_k):
            pass

        def __call__(self, img, fmt="rgb"):
            if emitir[0] is not None and not parar.is_set():
                emitir[0](img if fmt == "bgr" else np.ascontiguousarray(img[..., ::-1]))

        def close(self):
            pass

    spo.VideoWriterByImageIO = Emisor
    spo.print = lambda *a, **k: None  # setup() imprime toda su configuración en cada frase
    spo.print_cfg = lambda **k: None
    sdk = spo.StreamSDK(CFG, MOTORES)
    registrar, registro = sdk.avatar_registrar, {}

    def registrar_una_vez(ruta, **kw):  # la cara se registra una vez (0,15 s con foto), no en cada frase
        if ruta not in registro:
            registro[ruta] = registrar(ruta, **kw)
        return dict(registro[ruta])  # copia: setup() reescribe claves del dict
    sdk.avatar_registrar = registrar_una_vez

    def frase(audio16):
        n = math.ceil(len(audio16) / 16000 * 25)
        sdk.setup(cara, "/tmp/ditto", **AJUSTES)
        sdk.setup_Nd(N_d=n)
        aud = np.concatenate([np.zeros(TROZO[0] * 640, dtype=np.float32), audio16])
        largo = int(sum(TROZO) * 0.04 * 16000) + 80
        for i in range(0, len(aud), TROZO[1] * 640):
            if parar.is_set():
                break
            trozo = aud[i:i + largo]
            sdk.run_chunk(np.pad(trozo, (0, largo - len(trozo))), TROZO)
        if parar.is_set():  # callar: los hilos de Ditto miran stop_event cada segundo como mucho
            sdk.stop_event.set()
            for h in sdk.thread_list:
                h.join()
        else:
            sdk.close()

    calidad = [int(cv2.IMWRITE_JPEG_QUALITY), 85]
    frase(np.zeros(16000, dtype=np.float32))  # calentamiento: la primera frase de verdad ya no paga la carga
    reposo = cv2.imencode(".jpg", cv2.imread(cara), calidad)[1].tobytes()
    salida.put(("listo", round(time.time() - t0, 1), reposo))

    while True:
        pcm = entrada.get()
        parar.clear()
        cuenta = [0]

        def jpg(bgr):
            cuenta[0] += 1
            salida.put(("jpg", cv2.imencode(".jpg", bgr, calidad)[1].tobytes()))
        emitir[0] = jpg
        frase(resample_poly(np.frombuffer(pcm, dtype="<f4"), 2, 3).astype(np.float32))  # 24 kHz → 16 kHz
        emitir[0] = None
        salida.put(("fin", cuenta[0]))

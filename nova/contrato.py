"""Contrato websocket v1.1 entre un adaptador de plataforma y el motor (ver ARCHITECTURE.md).

Alambre fijo: el adaptador manda PCM int16 mono 48 kHz y recibe float32 mono 24 kHz. Quien remuestrea es el
adaptador (Meet ya va a 48/24; el teléfono a 8 kHz convierte él). Texto = JSON: el adaptador manda `hola` el
primero y luego eventos `{evento: ...}`; el motor manda órdenes `{cmd: ...}`.
"""

ENTRA = {"codec": "pcm_s16le", "rate": 48000, "channels": 1}
SALE = {"codec": "pcm_f32le", "rate": 24000, "channels": 1}
TIPOS = ("reunion", "llamada")
ORDENES = ("callar", "salir", "colgar", "ajuste")  # ajuste: {avatar: 2d|3d, cara: leila|daniel} (INFRA-1320, aditivo)
ESTADOS_LLAMADA = ("marcando", "sonando", "contestada", "colgada", "entrante")


def comprobar_hola(m: dict) -> str | None:
    """None si el saludo vale; si no, el motivo para cerrar la conexión (sin deriva silenciosa de formato)."""
    if m.get("evento") != "hola":
        return "el primer mensaje debe ser {evento: hola}"
    if m.get("tipo") not in TIPOS:
        return f"tipo {m.get('tipo')!r} no es {TIPOS}"
    if m.get("audio_in") != ENTRA or m.get("audio_out") != SALE:
        return f"audio declarado {m.get('audio_in')}/{m.get('audio_out')}; v1.1 exige {ENTRA}/{SALE}"
    return None

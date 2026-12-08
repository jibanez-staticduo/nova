"""Servicio Nova: API de sesiones + websocket v1.1 de los adaptadores + motor de turnos.

  POST   /sesiones                {tipo: reunion|llamada, destino: URL de Meet o número, persona?, ttl_s?, guion?,
                                   (reunion sin destino, o destino "nueva": la crea Nova y el código sale en `sala`),
                                   herramientas?: perfil de herramientas.PERFILES (ninguno por defecto),
                                   modelo?: el del cerebro rápido, uno de cerebros.ELEGIBLES (si no, el del perfil),
                                   modo?: lectura (lo de siempre) | agente (un Claude CLI por debajo, INFRA-1382),
                                   ruta?: litellm | claude — el proveedor del CLI, solo con modo agente,
                                   objetivo?: de qué va la reunión, contexto fijo de toda la sesión (máx. 4000)}
  GET    /sesiones                lo que hay en memoria (en curso y terminadas sin purgar):
                                  [{id, tipo, destino, persona, voz, idioma, modelo, modo, ruta, objetivo, avatar, cara, cuenta, ttl_s, fin}]
  PATCH  /sesiones/{id}           cambia en la sesión en marcha {voz?, idioma?, avatar?: 2d|3d, cara?}: la voz y el
                                  idioma afectan a lo que sale a partir de ahora y el vídeo se cambia sin salir de la
                                  reunión (409 con la sesión terminada)
  GET    /sesiones/{id}/estado    eventos de la sesión (transcripción, latencias por turno)
  GET    /sesiones/{id}/grabacion lo que oyó (WAV 48 kHz): lo usa el smoke test
  DELETE /sesiones/{id}           cuelga («Leave call») y borra el pod
  GET    /ws/{id}                 websocket del adaptador (contrato v1.1)
  GET    /ws/telefono             canal del adaptador telefónico del x86: se registra y recibe {cmd: llamar}
  GET    /perfiles                los perfiles (nombre, voz, idioma, soul, presentación); un perfil roto sale con su error
  PUT    /perfiles/{perfil}       crea o cambia un perfil (lo valida: 422 con el motivo); DELETE lo borra (`nova` no)
  POST   /perfil/login            pod de login de la sesión de Google de Nova, con {"cuenta": ...} (noVNC y CDP por
                                  port-forward); DELETE lo borra

Modo agente (INFRA-1382): la sesión crea además el pod `nova-cerebro-<id>` con el CLI de Claude, que solo habla con el
guard de este proceso — en su propio puerto 3030, `POST /cerebro/{id}/mcp` las herramientas y `POST /v1/messages` el
relay del LLM — y no tiene más salida que ese puerto (k8s/base/network-cerebro.yaml).

Guardarraíles de llamada (los decide el control, antes de que exista la sesión): solo números de la lista
permitida, una llamada a la vez, tope de minutos al día, y el canal del teléfono exige su token.
persona «probador» y «guion» solo se aceptan con NOVA_PROBADOR=1 (la usa scripts/smoke.py); en producción no está.
"""
import asyncio
import dataclasses
import io
import json
import os
import re
import secrets
import time

import aiohttp
import numpy as np
import soundfile as sf
from aiohttp import WSMsgType, web

from . import cli, guardia, kube
from .cerebros import ELEGIBLES, IDIOMAS, CerebroCadena
from .herramientas import PERFILES as HERRAMIENTAS, Caja
from .contrato import ENTRA, comprobar_hola
from .motor import Persona, Sesion, turnos, VOZ_ALTA
from . import perfiles
from .perfiles import NOMBRE, VOZ

TTL_MAX = 4 * 3600
OBJETIVO_MAX = 4000
AVATARES = ("2d", "3d")  # 2d: el robot del canvas; 3d: la cara realista de Ditto (servicio avatar/)
CARA_RE = re.compile(r"^[a-z0-9_-]{1,32}$")  # el nombre del fichero en /opt/caras del servicio avatar
MAX_SESIONES = 4       # cada reunión es un Chrome de hasta 2 Gi en ubuntu (x86)
PURGA_S = 1800         # una sesión terminada se olvida a la media hora
# INFRA-1382: el modo agente (un Claude CLI por debajo, con escritura confirmada en voz) llega apagado. La imagen es
# lo que hace falta para arrancar el cerebro del CLI: sin pin no hay modo agente, igual que sin adaptador no hay llamada.
MODOS = ("lectura", "agente")
RUTAS = ("litellm", "claude")
MODO_AGENTE = os.environ.get("NOVA_MODO_AGENTE", "0") == "1"
CLI_IMAGEN = os.environ.get("NOVA_CLI_IMAGE", "")
# validados porque van en el hash de la URL que lee la extensión: un `&ws=` colado mandaría el audio fuera
MEET = re.compile(r"^https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}(\?[\w=&-]*)?$")
CAIDA_S = 5.0          # el bot sale solo si el websocket cae más de esto
# el probador del smoke test: dice su guion a tiempos fijos y graba lo que oye; no contesta. Los perfiles que
# contestan vienen del ConfigMap vivo `nova-perfiles` (nova/perfiles.py).
PROBADOR = Persona(nombre="Probador", voz="daniel_clean_16s", presentacion={})
NUMEROS = {n.strip() for n in os.environ.get("NOVA_NUMEROS_PERMITIDOS", "").split(",") if n.strip()}
MINUTOS_DIA = float(os.environ.get("NOVA_MINUTOS_DIA", "60"))
TELEFONO_TOKEN = os.environ.get("NOVA_TELEFONO_TOKEN", "")
PROBADOR_PERMITIDO = os.environ.get("NOVA_PROBADOR", "") == "1"  # probador + guion: solo el smoke test; en producción no se pone
sesiones: dict[str, dict] = {}
telefono = {"ws": None}
# shortcut: el gasto vive en memoria y un reinicio lo pone a cero; pasarlo a un ConfigMap si el tope importa más
gasto = {"dia": "", "s": 0.0}


def gastado_hoy() -> float:
    hoy = time.strftime("%Y-%m-%d")
    if gasto["dia"] != hoy:
        gasto.update(dia=hoy, s=0.0)
    return gasto["s"]


async def probador(s: Sesion, cerebro, guion, fin):
    audios = [(float(t), await cerebro.hablar(texto), texto) for t, texto in guion]
    for t, a, texto in audios:
        await asyncio.sleep(max(0.0, s.t0 + t - time.monotonic()))
        s.ev("dice", texto=texto, dura_s=round(await s.hablar(a), 2))
    while time.monotonic() < fin and await s.entrada.get() is not None:
        pass


async def terminar(sid: str, motivo: str):
    x = sesiones.get(sid)
    if not x or x["fin"]:
        return
    x["fin"] = motivo
    s = x["sesion"]
    s.ev("terminada", motivo=motivo)
    if x["ws"] is not None and not x["ws"].closed:
        await s.orden("colgar" if s.tipo == "llamada" else "salir")
        await asyncio.sleep(3)  # que «Leave call» llegue antes de matar el Chrome: si no, queda un fantasma
    s.entrada.put_nowait(None)
    if s.tipo == "llamada" and s.t0:
        gastado_hoy()
        gasto["s"] += time.monotonic() - s.t0
    if x.get("pod"):
        await kube.borrar(x["pod"])
    if x.get("pod_cerebro"):  # el servicio antes que el pod: con él vivo, el DNS sigue apuntando a un pod muerto
        await kube.borrar(x["pod_cerebro"], "Service")
        await kube.borrar(x["pod_cerebro"])
    asyncio.get_running_loop().call_later(PURGA_S, sesiones.pop, sid, None)


async def correr(sid: str):
    x = sesiones[sid]
    s, http = x["sesion"], x["http"]
    persona = x["perfil"]
    if x["objetivo"]:  # tras el soul y antes de VOZ_ALTA: la regla de la ley sigue la última
        persona = dataclasses.replace(persona, soul=f"{persona.soul} Objetivo de esta reunión: {x['objetivo']}")
    contexto = persona.contexto_asr or f"Reunión con {persona.nombre}, la asistente."
    if x.get("cerebro_url"):  # modo agente: el CLI corre en su pod; aquí queda la carrera rápida y la boca
        cerebro = cli.CerebroRemoto(http, x["voz"], contexto, s.ev, x["idioma"], x["caja"], x["modelo"],
                                    x["cerebro_url"], sid)
    else:
        cerebro = CerebroCadena(http, x["voz"], contexto, s.ev, x["idioma"], x["caja"], x["modelo"])
    x["cerebro"] = cerebro  # PATCH /sesiones/{sid} le cambia voz e idioma en marcha (INFRA-1320)
    fin = s.t0 + x["ttl_s"]
    try:
        if x["persona"] == "probador":
            await probador(s, cerebro, x["guion"], fin)
        else:
            await turnos(s, cerebro, persona, fin)
    except Exception as e:  # noqa: BLE001 — la sesión muere con su motivo, el servicio sigue
        s.ev("error", detalle=repr(e)[:300])
    finally:
        await terminar(sid, "fin_del_motor")
        await http.close()


async def crear_sesion(req: web.Request):
    b = await req.json()
    tipo, destino = b.get("tipo"), str(b.get("destino", "")).strip()
    nueva = tipo == "reunion" and destino in ("", "nueva")  # sin sala: la crea Nova y el código llega en `sala`
    persona = b.get("persona", "nova")
    if not PROBADOR_PERMITIDO and (persona == "probador" or b.get("guion")):
        raise web.HTTPBadRequest(text="persona «probador» y «guion» solo con NOVA_PROBADOR=1")
    todos = {**await perfiles.cargar(), "probador": PROBADOR}
    perfil = todos.get(persona)
    if perfil is None:
        raise web.HTTPBadRequest(text=f"persona desconocida; hay {sorted(todos)}")
    if isinstance(perfil, str):
        raise web.HTTPBadRequest(text=perfil)
    ttl = min(int(b.get("ttl_s", 3600)), TTL_MAX)
    if sum(not x["fin"] for x in sesiones.values()) >= MAX_SESIONES:
        raise web.HTTPTooManyRequests(text=f"ya hay {MAX_SESIONES} sesiones en curso")
    nombre = b.get("nombre") or perfil.nombre
    if not NOMBRE.fullmatch(nombre):
        raise web.HTTPBadRequest(text="nombre: letras, espacios y .'- (máx. 40)")
    voz, idioma = b.get("voz") or perfil.voz, b.get("idioma") or perfil.idioma
    if not VOZ.fullmatch(voz):
        raise web.HTTPBadRequest(text="voz: un id de voz de omnivoice (letras, números, _ y -)")
    if idioma not in IDIOMAS:
        raise web.HTTPBadRequest(text=f"idioma: uno de {list(IDIOMAS)}")
    cuenta = b.get("cuenta") or kube.CUENTA  # con qué cuenta de Google entra a la reunión (INFRA-1390)
    if cuenta not in kube.CUENTAS:
        raise web.HTTPBadRequest(text=f"cuenta: una de {list(kube.CUENTAS)}")
    herramientas = b.get("herramientas") or "ninguno"
    if herramientas not in HERRAMIENTAS:
        raise web.HTTPBadRequest(text=f"herramientas: uno de {list(HERRAMIENTAS)}")
    modelo = b.get("modelo") or perfil.modelo
    if modelo and modelo not in ELEGIBLES:
        raise web.HTTPBadRequest(text=f"modelo: uno de {list(ELEGIBLES)}")
    if b.get("modelo") and HERRAMIENTAS[herramientas]:
        raise web.HTTPBadRequest(text="modelo: con herramientas solo contesta el residente (security, INFRA-1248)")
    modo = b.get("modo") or "lectura"
    if modo not in MODOS:
        raise web.HTTPBadRequest(text=f"modo: uno de {list(MODOS)}")
    ruta = b.get("ruta") or ""
    if ruta and modo != "agente":
        raise web.HTTPBadRequest(text="ruta: solo tiene sentido con modo agente")
    if modo == "agente":
        if not MODO_AGENTE:
            raise web.HTTPBadRequest(text="modo agente apagado (NOVA_MODO_AGENTE)")
        if tipo != "reunion":
            raise web.HTTPBadRequest(text="modo agente: solo reuniones; el teléfono no lo ha probado nadie")
        ruta = ruta or "litellm"
        if ruta not in RUTAS:
            raise web.HTTPBadRequest(text=f"ruta: una de {list(RUTAS)}")
        if ruta == "claude" and any(f.startswith("hindsight-") for f in HERRAMIENTAS[herramientas]):
            raise web.HTTPBadRequest(text="ruta claude: con un banco de memoria cargado nada sale del clúster (security, INFRA-1248)")
        if not CLI_IMAGEN:
            raise web.HTTPConflict(text="el cerebro del modo agente no está desplegado (NOVA_CLI_IMAGE)")
    avatar = b.get("avatar") or "2d"  # 2d: el robot; 3d: la cara realista (INFRA-1277), si está libre
    if avatar not in AVATARES:
        raise web.HTTPBadRequest(text=f"avatar: uno de {list(AVATARES)}")
    cara = str(b.get("cara") or "leila")  # la cara del 3d; si no existe en el servicio, se queda la suya (INFRA-1320)
    if not CARA_RE.fullmatch(cara):
        raise web.HTTPBadRequest(text="cara: letras, números, _ y - (máx. 32)")
    objetivo = str(b.get("objetivo") or "").strip()
    if len(objetivo) > OBJETIVO_MAX:
        raise web.HTTPBadRequest(text=f"objetivo: máx. {OBJETIVO_MAX} caracteres")
    if tipo == "reunion":
        if not nueva and not MEET.fullmatch(destino):
            raise web.HTTPBadRequest(text="reunion: destino https://meet.google.com/abc-defg-hij, "
                                          "o sin destino (o \"nueva\") para que la cree Nova")
    elif tipo == "llamada":
        if destino not in NUMEROS:
            raise web.HTTPForbidden(text="número fuera de la lista permitida")
        if any(x["sesion"].tipo == "llamada" and not x["fin"] for x in sesiones.values()):
            raise web.HTTPConflict(text="ya hay una llamada en curso: una a la vez")
        if telefono["ws"] is None or telefono["ws"].closed:
            raise web.HTTPServiceUnavailable(text="el adaptador telefónico no está conectado")
        queda = MINUTOS_DIA * 60 - gastado_hoy()
        if queda <= 0:
            raise web.HTTPTooManyRequests(text=f"tope de {MINUTOS_DIA:g} minutos de llamada al día agotado")
        ttl = int(min(ttl, queda))
    else:
        raise web.HTTPBadRequest(text="tipo: reunion | llamada")
    if tipo == "reunion" and any(x["cuenta"] == cuenta and not x["fin"] and x["sesion"].tipo == "reunion"
                                 for x in sesiones.values()):
        # el volumen cifrado de la cuenta se abre una sola vez: dos reuniones a la vez piden dos cuentas
        raise web.HTTPConflict(text=f"{cuenta} ya está en otra reunión: para dos a la vez, otra cuenta")
    sid = secrets.token_hex(16)  # es lo único que protege /estado, /grabacion y /ws de la sesión
    s = Sesion(id=sid, tipo=tipo)
    pod = f"nova-cerebro-{sid}" if modo == "agente" else None  # `cerebro`, sin prefijo, es el objeto del motor
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
    # la caja vive en la sesión, no en `correr`: el pod del cerebro puede pedirle tools/list antes de la primera vuelta
    caja = Caja(http, herramientas, s.ev, guardia.ESCRITURAS if modo == "agente" else ()) if HERRAMIENTAS[
        herramientas] else None
    sesiones[sid] = {"sesion": s, "persona": persona, "perfil": perfil, "destino": "" if nueva else destino, "voz": voz, "idioma": idioma, "modelo": modelo, "modo": modo, "ruta": ruta, "objetivo": objetivo, "herramientas": herramientas, "avatar": avatar, "cara": cara, "cuenta": cuenta, "ttl_s": ttl, "guion": b.get("guion", []), "ws": None,
                     "fin": None, "grabacion": [], "pod": f"nova-meet-{sid}" if tipo == "reunion" else None,
                     "caja": caja, "pod_cerebro": pod, "cerebro_url": kube.cerebro_url(sid) if pod else "",
                     "http": http}
    if tipo == "reunion":
        await kube.crear(kube.pod_reunion(sid, "" if nueva else destino, nombre, ttl, avatar, cara, cuenta))
        if pod:  # el modo agente piensa en su pod: sin secretos y sin más salida que el guard (INFRA-1382)
            await kube.crear(kube.pod_cerebro(sid, kube.MOTOR_URL, sid, ttl))
            await kube.crear(kube.servicio_cerebro(sid))
    else:  # marcar es una admisión del control: el adaptador marca y abre /ws/<sid>
        await telefono["ws"].send_str(json.dumps({"cmd": "llamar", "sesion": sid, "numero": destino}))
    s.ev("creada", tipo=tipo, destino="" if nueva else destino, persona=persona, voz=voz, idioma=idioma, modelo=modelo,
         modo=modo, ruta=ruta, herramientas=herramientas, avatar=avatar, cara=cara, cuenta=cuenta, ttl_s=ttl)
    return web.json_response({"id": sid}, status=201)


def _sesion(req):
    x = sesiones.get(req.match_info["sid"])
    if not x:
        raise web.HTTPNotFound()
    return x


async def listar_sesiones(req):
    """El panel del dashboard: las sesiones en memoria (en curso y terminadas sin purgar), sin los eventos."""
    return web.json_response([{"id": sid, "tipo": x["sesion"].tipo, "destino": x["destino"], "persona": x["persona"],
                               "voz": x["voz"], "idioma": x["idioma"], "modelo": x["modelo"], "modo": x["modo"],
                               "ruta": x["ruta"], "objetivo": x["objetivo"],
                               "avatar": x["avatar"], "cara": x["cara"], "cuenta": x["cuenta"], "ttl_s": x["ttl_s"],
                               "fin": x["fin"]}
                              for sid, x in sesiones.items()])


async def estado(req):
    x = _sesion(req)
    return web.json_response({"fin": x["fin"], "destino": x["destino"], "eventos": x["sesion"].eventos})


async def ajustar_sesion(req):
    """Lo que se cambia con la sesión en marcha (INFRA-1320): voz, idioma y vídeo, sin sacarla de la reunión."""
    x = _sesion(req)
    if x["fin"]:
        raise web.HTTPConflict(text="la sesión ya terminó")
    b = await req.json()
    if not isinstance(b, dict) or set(b) - {"voz", "idioma", "avatar", "cara"}:
        raise web.HTTPBadRequest(text="solo voz, idioma, avatar y cara")
    if "voz" in b:
        if not VOZ.fullmatch(str(b["voz"])):
            raise web.HTTPBadRequest(text="voz: un id de voz de omnivoice (letras, números, _ y -)")
        x["voz"] = str(b["voz"])
        if x.get("cerebro"):
            x["cerebro"].voz = x["voz"]
    if "idioma" in b:
        if b["idioma"] not in IDIOMAS:
            raise web.HTTPBadRequest(text=f"idioma: uno de {list(IDIOMAS)}")
        x["idioma"] = b["idioma"]
        if x.get("cerebro"):
            x["cerebro"].idioma = x["idioma"]  # whisper puede volver a cambiarlo si oye otro idioma
    if "avatar" in b:
        if b["avatar"] not in AVATARES:
            raise web.HTTPBadRequest(text=f"avatar: uno de {list(AVATARES)}")
        x["avatar"] = b["avatar"]
    if "cara" in b:
        if not CARA_RE.fullmatch(str(b["cara"])):
            raise web.HTTPBadRequest(text="cara: letras, números, _ y - (máx. 32)")
        x["cara"] = str(b["cara"])
    s = x["sesion"]
    s.ev("ajuste", voz=x["voz"], idioma=x["idioma"], avatar=x["avatar"], cara=x["cara"])
    if x["sesion"].tipo == "reunion" and x["ws"] is not None and not x["ws"].closed:  # la llamada no tiene vídeo
        await s.orden("ajuste", avatar=x["avatar"], cara=x["cara"])
    return web.json_response({k: x[k] for k in ("voz", "idioma", "avatar", "cara")})


async def grabacion(req):
    x = _sesion(req)
    a = np.frombuffer(b"".join(x["grabacion"]), np.int16)
    buf = io.BytesIO()
    sf.write(buf, a, ENTRA["rate"], format="WAV", subtype="PCM_16")
    return web.Response(body=buf.getvalue(), content_type="audio/wav")


async def login(req):
    """Pod de login de la sesión de Google de la cuenta que se pida (`{"cuenta": ...}`, por defecto la primera):
    noVNC en 127.0.0.1:6080 y CDP en 127.0.0.1:9222 del pod, se llega con `kubectl port-forward`. Se borra con DELETE."""
    if req.method == "DELETE":
        await kube.borrar(kube.LOGIN)
        return web.json_response({"pod": kube.LOGIN, "borrado": True})
    try:
        cuerpo = await req.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        cuerpo = {}
    cuenta = (cuerpo or {}).get("cuenta") or kube.CUENTA
    if cuenta not in kube.CUENTAS:
        return web.json_response({"error": f"cuenta: una de {list(kube.CUENTAS)}"}, status=422)
    await kube.crear(kube.pod_login(cuenta))
    return web.json_response({"pod": kube.LOGIN, "cuenta": cuenta,
                              "noVNC": "kubectl port-forward -n nova pod/nova-login 6080",
                              "cdp": "kubectl port-forward -n nova pod/nova-login 9222"}, status=201)


async def ver_perfiles(_):
    lista = [{"perfil": k, **({"error": p} if isinstance(p, str) else perfiles.a_dict(p))}
             for k, p in (await perfiles.cargar()).items()]
    return web.json_response({"perfiles": lista})


async def guardar_perfil(req):
    try:
        cuerpo = await req.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "el cuerpo es JSON"}, status=422)
    try:
        p = await perfiles.guardar(req.match_info["perfil"], cuerpo)
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=422)
    return web.json_response({"perfil": req.match_info["perfil"], **perfiles.a_dict(p)})


async def borrar_perfil(req):
    perfil = req.match_info["perfil"]
    if perfil == perfiles.DEFECTO:
        raise web.HTTPConflict(text=f"`{perfil}` es el perfil por defecto: se cambia, no se borra")
    if not await perfiles.borrar(perfil):
        raise web.HTTPNotFound(text=f"no hay perfil `{perfil}`")
    return web.json_response({"borrado": perfil})


async def borrar_sesion(req):
    await terminar(req.match_info["sid"], "delete")
    return web.json_response({"fin": _sesion(req)["fin"]})


async def ws_adaptador(req: web.Request):
    sid = req.match_info["sid"]
    x = sesiones.get(sid)
    ws = web.WebSocketResponse(max_msg_size=0)
    await ws.prepare(req)
    if not x or x["fin"]:
        await ws.close(code=4404, message=b"sesion desconocida o terminada")
        return ws
    s = x["sesion"]
    m = await ws.receive()
    motivo = "no es texto" if m.type != WSMsgType.TEXT else comprobar_hola(json.loads(m.data))
    if motivo:
        s.ev("hola_rechazado", motivo=motivo)
        await ws.close(code=4400, message=motivo.encode()[:120])
        return ws
    x["ws"], s.enviar_bytes, s.enviar_texto = ws, ws.send_bytes, ws.send_str
    s.ev("adaptador", tipo=json.loads(m.data)["tipo"])
    async for m in ws:
        if m.type == WSMsgType.BINARY and s.t0:
            if x["persona"] == "probador":  # solo el smoke test graba: una hora de reunión son ~345 MB
                x["grabacion"].append(m.data)
            s.entrada.put_nowait(m.data)
        elif m.type == WSMsgType.TEXT:
            e = json.loads(m.data)
            k = e.pop("evento", "?")
            empieza = k == "dentro" or (k == "llamada" and e.get("estado") == "contestada")
            if empieza and not s.t0:
                s.t0 = time.monotonic()
                asyncio.create_task(correr(sid))
            s.ev(k, **e)
            if k == "sala" and not x["destino"] and MEET.fullmatch(str(e.get("url", ""))):
                x["destino"] = e["url"]  # la sala que asignó Meet: ya se ve en GET /sesiones y /estado
            if k == "llamada" and e.get("estado") == "colgada":
                asyncio.create_task(terminar(sid, "colgada"))
    if x["ws"] is ws:  # se cayó y no ha vuelto otro: a los CAIDA_S, fuera
        await asyncio.sleep(CAIDA_S)
        if x["ws"] is ws:
            await terminar(sid, "websocket_caido")
    return ws


async def ws_telefono(req: web.Request):
    """El adaptador del x86 se registra aquí; por este canal recibe {cmd: llamar, sesion, numero}."""
    if not TELEFONO_TOKEN or not secrets.compare_digest(req.headers.get("Authorization", ""), f"Bearer {TELEFONO_TOKEN}"):
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    telefono["ws"] = ws
    print("telefono registrado", flush=True)
    async for _ in ws:
        pass
    if telefono["ws"] is ws:
        telefono["ws"] = None
    return ws


async def sano(_):
    return web.Response(text="ok")


# CONTRACT: nova.chat-completions.v1 — superficie OpenAI-compatible para el frontend de voz
# speech-to-speech (DGX-1886). El frontend hace STT/TTS/VAD/barge-in; aquí solo piensa el cerebro
# (CerebroCadena.frases, el mismo seam que consume el motor). `model` elige el perfil (vacío = nova).
# caja=None SIEMPRE: modo lectura, sin herramientas de escritura que consentir — el gate de
# consentimiento y el name-trigger viven en el motor Meet/teléfono (turnos), que sigue su camino aparte.
async def chat_completions(req: web.Request):
    b = await req.json()
    nombre = str(b.get("model") or perfiles.DEFECTO)
    todos = await perfiles.cargar()
    perfil = todos.get(nombre) or todos.get(perfiles.DEFECTO)
    if perfil is None or isinstance(perfil, str):
        raise web.HTTPBadRequest(text=f"perfil desconocido: {nombre}")
    # el frontend manda su propio system de voz: lo sustituye el soul de Nova (+ la ley AI Act, VOZ_ALTA)
    historia = [m for m in (b.get("messages") or []) if m.get("role") in ("user", "assistant")]
    mensajes = [{"role": "system", "content": perfil.soul + VOZ_ALTA}, *historia]
    cid, creado, model = "chatcmpl-" + secrets.token_hex(12), int(time.time()), nombre

    def chunk(delta, finish=None):
        return {"id": cid, "object": "chat.completion.chunk", "created": creado, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    async def frases():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
            cerebro = CerebroCadena(http, perfil.voz, "", lambda *a, **k: None, perfil.idioma, None, perfil.modelo)
            async for frase in cerebro.frases(mensajes):
                yield frase

    if not b.get("stream"):  # cliente genérico no-streaming: una respuesta JSON con el texto junto
        texto = " ".join([f async for f in frases()])
        return web.json_response({"id": cid, "object": "chat.completion", "created": creado, "model": model,
                                  "choices": [{"index": 0, "message": {"role": "assistant", "content": texto},
                                               "finish_reason": "stop"}]})
    out = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await out.prepare(req)
    await out.write(b"data: " + json.dumps(chunk({"role": "assistant"}), ensure_ascii=False).encode() + b"\n\n")
    try:
        async for frase in frases():
            await out.write(b"data: " + json.dumps(chunk({"content": frase + " "}), ensure_ascii=False).encode() + b"\n\n")
    except Exception:  # noqa: BLE001 — el cerebro mudo no tumba el stream: una línea hablable y cierra
        await out.write(b"data: " + json.dumps(chunk({"content": "Ahora mismo no puedo contestar."}), ensure_ascii=False).encode() + b"\n\n")
    await out.write(b"data: " + json.dumps(chunk({}, finish="stop"), ensure_ascii=False).encode() + b"\n\n")
    await out.write(b"data: [DONE]\n\n")
    await out.write_eof()
    return out


# DGX-1948: el cliente de voz que abre la conversación pide calentar el alma del perfil (mismo `model` que
# chat_completions); lo lanza al conectar y olvida. Responde 204 en cuanto encola el prefijo; el calentado corre
# en una tarea de fondo (el cliente cierra la conexión al instante: si se awaiteara, aiohttp cancelaría el prefill)
# y su fallo nunca se ve.
_warm_tasks: set[asyncio.Task] = set()


async def _calentar(perfil):
    async with aiohttp.ClientSession() as http:
        cerebro = CerebroCadena(http, perfil.voz, "", lambda *a, **k: None, perfil.idioma, None, perfil.modelo)
        await cerebro.warm([{"role": "system", "content": perfil.soul + VOZ_ALTA}])


async def warm(req: web.Request):
    b = await req.json()
    nombre = str(b.get("model") or perfiles.DEFECTO)
    todos = await perfiles.cargar()
    perfil = todos.get(nombre) or todos.get(perfiles.DEFECTO)
    if perfil is not None and not isinstance(perfil, str):
        t = asyncio.create_task(_calentar(perfil))
        _warm_tasks.add(t)
        t.add_done_callback(_warm_tasks.discard)
    return web.Response(status=204)


def app() -> web.Application:
    a = web.Application()
    a.add_routes([web.get("/healthz", sano),
                  web.post("/v1/chat/completions", chat_completions),
                  web.post("/warm", warm),
                  web.post("/sesiones", crear_sesion),
                  web.get("/sesiones", listar_sesiones),
                  web.get("/sesiones/{sid}/estado", estado),
                  web.get("/sesiones/{sid}/grabacion", grabacion),
                  web.delete("/sesiones/{sid}", borrar_sesion),
                  web.patch("/sesiones/{sid}", ajustar_sesion),
                  web.get("/perfiles", ver_perfiles),
                  web.put("/perfiles/{perfil}", guardar_perfil), web.delete("/perfiles/{perfil}", borrar_perfil),
                  web.post("/perfil/login", login), web.delete("/perfil/login", login),
                  web.get("/ws/telefono", ws_telefono),
                  web.get("/ws/{sid}", ws_adaptador)])
    a.on_startup.append(lambda _: perfiles.sembrar())
    return a


async def levantar():
    """Dos puertos en un proceso: la API de sesiones en 8080 y el guard del modo agente en 3030 (INFRA-1382).

    El guard vive aquí porque necesita las sesiones vivas del proceso: es el único sitio desde el que puede preguntar
    «¿lo confirmas?» y el único al que el pod del cerebro tiene ruta.
    """
    motores = [(app(), int(os.environ.get("PORT", "8080"))), (guardia.app(sesiones), guardia.PUERTO)]
    for a, puerto in motores:
        runner = web.AppRunner(a)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", puerto).start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(levantar())

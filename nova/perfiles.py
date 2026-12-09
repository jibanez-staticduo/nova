"""Perfiles de Nova: un YAML por perfil en el ConfigMap vivo `nova-perfiles`, que escribe solo esta API
(`GET/PUT/DELETE /perfiles`, el panel del DGX dashboard es su proxy). No lo gestiona ArgoCD: git
(`k8s/base/perfiles/`) es solo la semilla que va en la imagen y se copia si el ConfigMap no existe
(INFRA-1250, veredicto de company-architect del 10-11). Se valida al escribir y al leer; un perfil roto no tumba
a los demás. Los cambios valen para las sesiones nuevas.

    nombre: Nova                 # cómo contesta, se presenta y la llaman
    voz: daniel                  # id de voz de omnivoice
    idioma: es                   # con el que empieza (es | en | ru)
    soul: |                      # rol, carácter y forma de hablar: el prompt de sistema
      Eres Nova, …
    presentacion:                # primera frase por idioma; tiene que decir que es una IA (AI Act art. 50)
      es: Hola, soy Nova, una inteligencia artificial.
    alias: [no va]               # opcional: otras formas en que whisper oye el nombre
    contexto_asr: …              # opcional: pista de vocabulario para whisper
    modelo: anthropic-haiku-5-5  # opcional: el del cerebro rápido (uno de cerebros.ELEGIBLES)
"""
import asyncio
import dataclasses
import os
import re
import time
from pathlib import Path

import yaml

from . import kube
from .cerebros import ELEGIBLES, IDIOMAS
from .motor import Persona

CM = "nova-perfiles"
SEMILLA = Path(os.environ.get("NOVA_PERFILES_SEMILLA", "/app/perfiles"))
DEFECTO = "nova"            # el que se pide sin `persona`: no se borra
RESERVADOS = {"probador"}   # el del smoke test vive en código
CACHE_S = 5.0
NOMBRE = re.compile(r"^[\w .'-]{1,40}$")
VOZ = re.compile(r"^[\w-]{1,60}$")
PERFIL = re.compile(r"^[a-z0-9-]{1,40}$")
ES_IA = re.compile(r"inteligencia artificial|\bIA\b|artificial intelligence|\bAI\b|искусственн", re.I)
MAX_TEXTO = 8000           # soul y contexto_asr: un prompt, no un documento (security, INFRA-1250)
MAX_FRASE = 300            # una presentación es una frase
CLAVES = {"nombre", "voz", "idioma", "soul", "presentacion", "alias", "contexto_asr", "modelo"}
_cache = {"t": -CACHE_S, "perfiles": {}}
_escritura = asyncio.Lock()


def validar(d) -> Persona:
    if not isinstance(d, dict):
        raise ValueError("el perfil es un mapa")
    if sobra := set(d) - CLAVES:
        raise ValueError(f"claves desconocidas {sorted(sobra)}; valen {sorted(CLAVES)}")
    if falta := {"nombre", "soul", "presentacion"} - set(d):
        raise ValueError(f"faltan {sorted(falta)}")
    p = Persona(**{k: v for k, v in d.items() if k != "alias"}, alias=tuple(d.get("alias") or ()))
    if not isinstance(p.nombre, str) or not NOMBRE.fullmatch(p.nombre):
        raise ValueError("nombre: letras, espacios y .'- (máx. 40)")
    if not isinstance(p.voz, str) or not VOZ.fullmatch(p.voz):
        raise ValueError("voz: un id de voz de omnivoice")
    if p.idioma not in IDIOMAS:
        raise ValueError(f"idioma: uno de {list(IDIOMAS)}")
    if not isinstance(p.soul, str) or not p.soul.strip() or len(p.soul) > MAX_TEXTO:
        raise ValueError(f"soul: el texto con el rol y la forma de hablar (máx. {MAX_TEXTO} caracteres)")
    if not isinstance(p.presentacion, dict) or p.idioma not in p.presentacion:
        raise ValueError(f"presentacion: un mapa idioma → frase, con al menos la de `{p.idioma}`")
    for idioma, frase in p.presentacion.items():
        if idioma not in IDIOMAS:
            raise ValueError(f"presentacion.{idioma}: idioma desconocido; valen {list(IDIOMAS)}")
        if not isinstance(frase, str) or len(frase) > MAX_FRASE or not ES_IA.search(frase):
            raise ValueError(f"presentacion.{idioma}: una frase (máx. {MAX_FRASE}) que diga que es una inteligencia artificial (AI Act art. 50)")
    if not isinstance(d.get("alias", []), list) or not all(isinstance(a, str) and a.strip() for a in p.alias):
        raise ValueError("alias: lista de textos")
    if not isinstance(p.contexto_asr, str) or len(p.contexto_asr) > MAX_TEXTO:
        raise ValueError(f"contexto_asr: un texto (máx. {MAX_TEXTO} caracteres)")
    if p.modelo and p.modelo not in ELEGIBLES:
        raise ValueError(f"modelo: uno de {list(ELEGIBLES)}")
    return p


def leer(texto: str) -> Persona:
    return validar(yaml.safe_load(texto))


def a_dict(p: Persona) -> dict:
    return {**dataclasses.asdict(p), "alias": list(p.alias)}


def _de_datos(data: dict) -> dict[str, Persona | str]:
    """{perfil: Persona} y, para los que no valen, {perfil: «el error»}."""
    perfiles = {}
    for clave, texto in sorted((data or {}).items()):
        perfil = clave.removesuffix(".yaml")
        if clave.endswith(".yaml") and PERFIL.fullmatch(perfil):
            try:
                perfiles[perfil] = leer(texto)
            except Exception as e:  # noqa: BLE001 — el error es la respuesta a quien pida ese perfil
                perfiles[perfil] = f"perfil {perfil} inválido: {e}"
    return perfiles


async def sembrar():
    """Al arrancar: si el ConfigMap no existe, lo crea con la semilla de la imagen; si lo creó ArgoCD (antes de
    INFRA-1250 lo gestionaba él), le quita la marca para que no lo dé por suyo."""
    cm = await kube.cm_leer(CM)
    if cm is None:
        datos = {f.name: f.read_text() for f in sorted(SEMILLA.glob("*.yaml"))}
        await kube.cm_escribir({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": CM}, "data": datos})
    elif (cm["metadata"].get("annotations") or {}).pop("argocd.argoproj.io/tracking-id", None):
        await kube.cm_escribir(cm)


async def cargar() -> dict[str, Persona | str]:
    if time.monotonic() - _cache["t"] > CACHE_S:
        cm = await kube.cm_leer(CM)
        _cache.update(t=time.monotonic(), perfiles=_de_datos((cm or {}).get("data")))
    return _cache["perfiles"]


async def _cambiar(cambio):
    """Lee, cambia y reescribe el ConfigMap con su resourceVersion; si otro escribió en medio, vuelve a leer."""
    async with _escritura:
        for _ in range(5):
            cm = await kube.cm_leer(CM)
            if cm is None:
                raise RuntimeError(f"no existe el ConfigMap {CM}")
            cm["data"] = cm.get("data") or {}
            cambio(cm["data"])
            if await kube.cm_escribir(cm):
                _cache["t"] = -CACHE_S
                return
        raise RuntimeError(f"{CM}: conflicto de escritura 5 veces seguidas")


async def guardar(perfil: str, d: dict) -> Persona:
    if not PERFIL.fullmatch(perfil) or perfil in RESERVADOS:
        raise ValueError("perfil: minúsculas, números y - (máx. 40), y no `probador`")
    p = validar(d)
    texto = yaml.safe_dump(a_dict(p), allow_unicode=True, sort_keys=False, width=120)
    await _cambiar(lambda data: data.__setitem__(f"{perfil}.yaml", texto))
    return p


async def borrar(perfil: str) -> bool:
    """False si no existía."""
    existia = []
    await _cambiar(lambda data: existia.append(data.pop(f"{perfil}.yaml", None) is not None))
    return existia[-1]

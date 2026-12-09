"""Perfiles: la semilla vale, se crean/cambian/borran en el ConfigMap validando el AI Act al escribir, uno roto no
tumba a los demás, y el motor contesta y se presenta con el nombre del perfil."""
import asyncio
import time

import pytest

from nova import perfiles
from nova.motor import turnos
from test_motor import SILENCIO, VOZ, Falso, hablar_al_motor, sesion

LIA = {"nombre": "Lía", "voz": "daniel", "idioma": "es", "soul": "Eres Lía, la recepcionista.",
       "presentacion": {"es": "Hola, soy Lía, una inteligencia artificial."}}


def test_la_semilla_crea_el_configmap_y_vale(configmaps):
    asyncio.run(perfiles.sembrar())
    p = asyncio.run(perfiles.cargar())
    assert {"nova", "lia"} <= set(p)
    assert all(not isinstance(x, str) for x in p.values()), p


def test_sembrar_no_pisa_lo_editado_y_quita_la_marca_de_argocd(configmaps):
    configmaps["nova-perfiles"] = {"metadata": {"name": "nova-perfiles", "resourceVersion": "7",
                                                "annotations": {"argocd.argoproj.io/tracking-id": "nova:x"}},
                                   "data": {"solo.yaml": "nombre: x"}}
    asyncio.run(perfiles.sembrar())
    cm = configmaps["nova-perfiles"]
    assert cm["data"] == {"solo.yaml": "nombre: x"} and not cm["metadata"]["annotations"]


@pytest.mark.parametrize("cambio, error", [
    ({"presentacion": {"es": "Hola, soy Lía."}}, "inteligencia artificial"),
    ({"presentacion": {"fr": "Bonjour, une IA."}}, "al menos la de `es`"),
    ({"rol": "recepcionista"}, "claves desconocidas"),
    ({"idioma": "fr"}, "idioma"),
    ({"nombre": "Lía&ws=x"}, "nombre"),
    ({"soul": ""}, "soul"),
    ({"soul": "x" * 8001}, "soul"),
    ({"nombre": "Lía\n"}, "nombre"),
    ({"alias": "no va"}, "alias"),
])
def test_un_perfil_mal_escrito_no_se_guarda(configmaps, cambio, error):
    asyncio.run(perfiles.sembrar())
    with pytest.raises(ValueError, match=error):
        asyncio.run(perfiles.guardar("lia2", {**LIA, **cambio}))
    assert "lia2.yaml" not in configmaps["nova-perfiles"]["data"]


def test_guardar_cambiar_y_borrar(configmaps):
    asyncio.run(perfiles.sembrar())
    asyncio.run(perfiles.guardar("recepcion", LIA))
    assert asyncio.run(perfiles.cargar())["recepcion"].nombre == "Lía"  # la caché se invalida al escribir
    asyncio.run(perfiles.guardar("recepcion", {**LIA, "nombre": "Lola", "presentacion": {"es": "Soy Lola, una IA."}}))
    assert asyncio.run(perfiles.cargar())["recepcion"].nombre == "Lola"
    assert asyncio.run(perfiles.borrar("recepcion")) and not asyncio.run(perfiles.borrar("recepcion"))
    with pytest.raises(ValueError, match="probador"):
        asyncio.run(perfiles.guardar("probador", LIA))


def test_uno_roto_no_tumba_a_los_demas(configmaps):
    asyncio.run(perfiles.sembrar())
    configmaps["nova-perfiles"]["data"]["rota.yaml"] = "nombre: ["
    p = asyncio.run(perfiles.cargar())
    assert p["nova"].nombre == "Nova" and "rota inválido" in p["rota"]


def test_contesta_por_su_nombre_y_se_presenta_con_el_del_perfil():
    lia = perfiles.validar(LIA)
    assert lia.llamada().search("oye, lía, ¿a qué hora abrís?") and not lia.llamada().search("Nova, ¿y mañana?")
    s, c = sesion(), Falso(["Lía, ¿a qué hora abrís?"])

    async def main():
        t = asyncio.create_task(turnos(s, c, lia, time.monotonic() + 4))
        await hablar_al_motor(s, VOZ, SILENCIO)
        await t
    asyncio.run(main())
    dichos = [e["texto"] for e in s.eventos if e["evento"] == "dice"]
    assert dichos[0] == "Hola, soy Lía, una inteligencia artificial."
    assert c.pedidas == ["Lía, ¿a qué hora abrís?"]

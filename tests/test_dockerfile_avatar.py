"""Guardia de avatar/Dockerfile (DGX-2065): zlib1g se instala una sola vez, en la capa apt final.

Nombrarlo también en la capa apt temprana la hace redundante y deja la trampa: cualquier
edición futura de esa línea cambia su clave de caché y reconstruye torch/TensorRT (el build
en frío que mató v0.1.47 y v0.1.48, exit 124, DGX-2052).
"""
from pathlib import Path

DOCKERFILE = Path(__file__).parent.parent / "avatar" / "Dockerfile"


def instrucciones_run():
    """Las instrucciones RUN del Dockerfile, con las líneas continuadas unidas y sin comentarios."""
    instrucciones, actual = [], ""
    for linea in (l for l in DOCKERFILE.read_text().splitlines() if not l.lstrip().startswith("#")):
        if linea.endswith("\\"):
            actual += linea[:-1]
            continue
        instrucciones.append((actual + linea).strip())
        actual = ""
    return [i for i in instrucciones if i.startswith("RUN")]


def test_zlib1g_solo_en_la_capa_final():
    runs = instrucciones_run()
    con_zlib = [r for r in runs if "zlib1g" in r]
    assert len(con_zlib) == 1, f"zlib1g debe nombrarse en un solo RUN, hay {len(con_zlib)}"
    apt = [r for r in runs if "apt-get" in r]
    assert con_zlib[0] == apt[-1], "zlib1g debe instalarse en la última capa apt (la final)"


def test_sin_comentario_contradictorio():
    """La única verdad vive en el comentario de la capa final; el de la temprana murió con #114."""
    assert "caché de esta capa" not in DOCKERFILE.read_text()

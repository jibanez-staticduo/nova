"""Guard de los pines de producción (DGX-2064).

Lo que despliega ArgoCD tiene que salir del release, no de un build suelto de CI: el pin del
avatar se quedó en ci-bb5850a (run de dgx-infra del 21-11) y el fix de zlib1g (CVE-2026-85091)
publicado en v0.1.49 no llegó al pod. `release.yml` construye las cuatro imágenes de cada tag,
así que en prod no tiene sentido ningún tag `ci-*`.
"""
from pathlib import Path

import yaml

PROD = Path(__file__).parent.parent / "k8s" / "overlays" / "prod" / "kustomization.yaml"


def test_prod_sin_pines_a_builds_de_ci():
    imagenes = yaml.safe_load(PROD.read_text())["images"]
    assert imagenes, "el overlay de prod debe fijar las imágenes"
    for img in imagenes:
        nombre = img["name"].rsplit("/", 1)[-1]
        assert img.get("digest"), f"{nombre}: el pin lleva tag y digest juntos"
        assert not img["newTag"].startswith("ci-"), (
            f"{nombre}: pin de prod en {img['newTag']}; solo vale una imagen publicada por el release (v*)"
        )

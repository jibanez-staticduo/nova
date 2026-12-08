import copy
import os
from pathlib import Path

import pytest

# la semilla de verdad del repo: los tests validan también lo que va en la imagen
os.environ.setdefault("NOVA_PERFILES_SEMILLA", str(Path(__file__).parent.parent / "k8s/base/perfiles"))

from nova import kube, perfiles  # noqa: E402


@pytest.fixture(autouse=True)
def configmaps(monkeypatch):
    """La API de Kubernetes de mentira: los ConfigMaps en un dict, con resourceVersion y 409 como la de verdad."""
    cms = {}

    async def leer(nombre):
        return copy.deepcopy(cms.get(nombre))

    async def escribir(cm):
        nombre, rv = cm["metadata"]["name"], cm["metadata"].get("resourceVersion")
        actual = cms.get(nombre)
        if (actual is None) != (rv is None) or (actual and actual["metadata"]["resourceVersion"] != rv):
            return False
        cm = copy.deepcopy(cm)
        cm["metadata"]["resourceVersion"] = str(int(rv or 0) + 1)
        cms[nombre] = cm
        return True
    monkeypatch.setattr(kube, "cm_leer", leer)
    monkeypatch.setattr(kube, "cm_escribir", escribir)
    perfiles._cache["t"] = -perfiles.CACHE_S
    return cms

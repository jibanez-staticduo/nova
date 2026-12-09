"""Guardia del despliegue del avatar (SC-7263): el deadline de rollout cubre lo que tarda bajar la imagen.

La imagen son 4,56 GB comprimidos en 11 capas y el nodo `ubuntu` se los baja enteros cuando hay capa nueva: medido
el 05-12, 36 y 28 min en dos deploys seguidos. Con el default de 600 s cada bump de versión saltaba
KubeDeploymentRolloutStuck (incidente de Keep «workload-degraded · nova-avatar») sobre un rollout sano.
"""
from pathlib import Path

import yaml

AVATAR = Path(__file__).parent.parent / "k8s" / "base" / "avatar.yaml"

BAJADA_MIN = 45  # lo que tarda en frío bajar la imagen (SC-7263); el deadline tiene que dar margen


def despliegue():
    docs = yaml.safe_load_all(AVATAR.read_text())
    return next(d for d in docs if d and d.get("kind") == "Deployment")


def test_deadline_de_rollout_cubre_la_bajada_de_imagen():
    deadline = despliegue()["spec"].get("progressDeadlineSeconds")
    assert deadline and deadline >= BAJADA_MIN * 60, (
        f"progressDeadlineSeconds={deadline}: por debajo de lo que tarda bajar la imagen ({BAJADA_MIN} min) "
        "y cada bump de versión dispara KubeDeploymentRolloutStuck sobre un rollout sano (SC-7263)"
    )

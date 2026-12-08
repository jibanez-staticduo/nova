"""Pods de la sesión (uno por reunión: el de Chrome, y el del cerebro en el modo agente) y de login de la sesión de
Google, con las imágenes de `meet/` y `Dockerfile.cerebro`. API de Kubernetes en el clúster, sin cliente."""
import os
import re
import ssl

import aiohttp

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
API = "https://kubernetes.default.svc"
NS = os.environ.get("NOVA_NS", "nova")
IMAGEN = os.environ.get("NOVA_MEET_IMAGE", "")


def _cliente():
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    token = open(f"{SA}/token").read().strip()
    return aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}, connector=aiohttp.TCPConnector(ssl=ctx))


NOVA_TCP = os.environ.get("NOVA_TCP", "nova.nova.svc.cluster.local:8080")
AVATAR_WS = os.environ.get("NOVA_AVATAR_WS", "")  # la cara realista (servicio avatar/)

# Cuentas de Google con sesión en el PVC, una carpeta de Chrome por cuenta (INFRA-1390): la sesión de cada
# una se abre una vez en el pod de login y las reuniones de esa cuenta la copian a su /tmp.
CUENTAS = ("cuenta-nova@example.com", "cuenta-secundaria@example.com")
CUENTA = CUENTAS[0]


def perfil_de(cuenta: str) -> str:
    return f"/perfil/cuentas/{cuenta}"


def pvc_de(cuenta: str) -> str:
    """Un volumen cifrado por cuenta: el de LUKS se abre una sola vez, así que dos reuniones a la vez piden dos
    cuentas. El de la primera conserva el nombre de siempre para no perder el login que ya tiene."""
    return "nova-perfil" if cuenta == CUENTA else "nova-perfil-" + re.sub(r"[^a-z0-9]+", "-", cuenta.lower()).strip("-")


def _spec(nombre_pod: str, etiquetas: dict, contenedor: dict, volumenes: list, deadline_s: int) -> dict:
    """Lo común de los pods que crea Nova: sin SA, preemptible, sin escalar privilegios, en `ubuntu`."""
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": nombre_pod, "labels": etiquetas},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": deadline_s,
            "automountServiceAccountToken": False,
            "priorityClassName": "preemptible",
            "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
                {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In", "values": ["ubuntu"]}]}]}}},
            "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [contenedor],
            "volumes": volumenes,
        },
    }


def _pod(nombre_pod: str, etiquetas: dict, env: list, deadline_s: int, perfil_ro: bool, pvc: str) -> dict:
    return _spec(nombre_pod, etiquetas, {
        "name": "chrome", "image": IMAGEN, "env": env,
        "resources": {"requests": {"cpu": "500m", "memory": "768Mi"}, "limits": {"memory": "2Gi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}, {"name": "shm", "mountPath": "/dev/shm"},
                         {"name": "perfil", "mountPath": "/perfil", "readOnly": perfil_ro}],
    }, [{"name": "tmp", "emptyDir": {}},
        {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"}},
        # la sesión de Google de Nova (perfil de Chrome); la escribe solo el pod de login
        {"name": "perfil", "persistentVolumeClaim": {"claimName": pvc, "readOnly": perfil_ro}}],
        deadline_s)


def pod_reunion(sid: str, url: str, nombre: str, ttl_s: int, avatar: str = "2d", cara: str = "leila",
                cuenta: str = CUENTA) -> dict:
    return _pod(f"nova-meet-{sid}", {"app.kubernetes.io/name": "nova-meet", "nova/sesion": sid},
                [{"name": "URL", "value": url}, {"name": "NOMBRE", "value": nombre},
                 {"name": "PERFIL", "value": perfil_de(cuenta)},
                 {"name": "NOVA_WS", "value": f"ws://{NOVA_TCP}/ws/{sid}"},  # el puente del pod → motor
                 # la extensión habla con el puente (127.0.0.1): un ws:// remoto desde https se bloquea
                 {"name": "WS", "value": "ws://127.0.0.1:8772/"},
                 # la url siempre: un pod que arranca en 2d tiene que poder encender la cara en marcha (INFRA-1320);
                 # con el servicio avatar fuera del clúster AVATAR_WS va vacío y el vídeo se queda en el robot
                 {"name": "NOVA_AVATAR_WS", "value": AVATAR_WS},
                 {"name": "NOVA_AVATAR_MODO", "value": avatar},  # con qué vídeo arranca (2d = robot, INFRA-1286)
                 {"name": "NOVA_CARA", "value": cara}],  # qué cara pide al servicio avatar (INFRA-1320)
                ttl_s + 120, perfil_ro=True, pvc=pvc_de(cuenta))  # el TTL del motor manda; el deadline es la red si el motor muere


# INFRA-1382: el pod del cerebro. La imagen lleva el CLI de Claude y `nova/cerebrod.py`; `NOVA_GUARDIA_URL` es la raíz
# del motor, que es lo ÚNICO a lo que este pod tiene salida (k8s/base/network-cerebro.yaml).
CEREBRO_IMAGEN = os.environ.get("NOVA_CLI_IMAGE", "")
CEREBRO_PUERTO = 8090
MOTOR_URL = os.environ.get("NOVA_GUARDIA_URL", "http://nova.nova.svc.cluster.local:3030")


def pod_cerebro(sid: str, base_url: str, token: str, ttl_s: int) -> dict:
    """Un pod por sesión agente: sin ServiceAccount, sin secretos de fuentes y sin ruta al AgentGateway.

    `base_url` es la raíz del motor (el relay del LLM y el guard) y `token` el id de la sesión: el pod no recibe la
    key de LiteLLM ni ninguna credencial de Jira o Hindsight, solo el bearer con el que se presenta (security,
    INFRA-1386). Lo escribible es un emptyDir que muere con el pod: no hay PVC que proteger.
    """
    return _spec(f"nova-cerebro-{sid}", {"app.kubernetes.io/name": "nova-cerebro", "nova/sesion": sid}, {
        "name": "cerebro", "image": CEREBRO_IMAGEN,
        "ports": [{"containerPort": CEREBRO_PUERTO}],  # sin sonda: la red del pod no deja entrar al nodo (network-cerebro.yaml)
        "env": [{"name": "NOVA_TOKEN", "value": token},
                {"name": "NOVA_GUARDIA_URL", "value": f"{MOTOR_URL}/cerebro/{sid}/mcp"},
                {"name": "ANTHROPIC_BASE_URL", "value": base_url},
                # donde escribe el CLI (la config, el historial): todo dentro del emptyDir, lo honra `cerebrod`
                {"name": "CLAUDE_CONFIG_DIR", "value": "/tmp/claude"}],
        "resources": {"requests": {"cpu": "100m", "memory": "384Mi"}, "limits": {"memory": "1Gi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
    }, [{"name": "tmp", "emptyDir": {}}], ttl_s + 120)


def cerebro_url(sid: str) -> str:
    """Por DNS del servicio headless: el motor no necesita saber la IP del pod (enterarse sería vigilarlo)."""
    return f"http://nova-cerebro-{sid}.nova.svc.cluster.local:{CEREBRO_PUERTO}/pensar"


def servicio_cerebro(sid: str) -> dict:
    """Headless: el motor lo alcanza por DNS sin saber su IP (enterarse de la IP sería vigilar el pod)."""
    return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": f"nova-cerebro-{sid}"},
            "spec": {"clusterIP": "None", "publishNotReadyAddresses": True,
                     "selector": {"app.kubernetes.io/name": "nova-cerebro", "nova/sesion": sid},
                     "ports": [{"port": CEREBRO_PUERTO, "protocol": "TCP"}]}}


LOGIN = "nova-login"


def pod_login(cuenta: str = CUENTA) -> dict:
    """Chrome sobre el perfil de esa cuenta + noVNC en 127.0.0.1:6080 y CDP en 127.0.0.1:9222 del pod
    (kubectl port-forward), 30 min."""
    return _pod(LOGIN, {"app.kubernetes.io/name": LOGIN},
                [{"name": "MODO", "value": "login"}, {"name": "PERFIL", "value": perfil_de(cuenta)}],
                1800, perfil_ro=False, pvc=pvc_de(cuenta))


def _plural(kind: str) -> str:
    return "services" if kind == "Service" else "pods"


async def crear(obj: dict):
    async with _cliente() as c, c.post(f"{API}/api/v1/namespaces/{NS}/{_plural(obj['kind'])}", json=obj) as r:
        if r.status >= 300:
            raise RuntimeError(f"crear {obj['kind'].lower()} {obj['metadata']['name']}: "
                               f"{r.status} {(await r.text())[:300]}")


async def borrar(nombre: str, kind: str = "Pod"):
    url = f"{API}/api/v1/namespaces/{NS}/{_plural(kind)}/{nombre}"
    async with _cliente() as c, c.delete(url) as r:
        if r.status not in (200, 202, 404):
            raise RuntimeError(f"borrar {kind.lower()} {nombre}: {r.status} {(await r.text())[:300]}")


# ConfigMaps: solo `nova-perfiles` (Role con resourceNames; nova/perfiles.py)
async def cm_leer(nombre: str) -> dict | None:
    async with _cliente() as c, c.get(f"{API}/api/v1/namespaces/{NS}/configmaps/{nombre}") as r:
        if r.status == 404:
            return None
        if r.status >= 300:
            raise RuntimeError(f"leer configmap {nombre}: {r.status} {(await r.text())[:300]}")
        return await r.json()


async def cm_escribir(cm: dict) -> bool:
    """Crea (sin resourceVersion) o reemplaza con el resourceVersion leído. False = otro escribió antes (409)."""
    nombre = cm["metadata"]["name"]
    url = f"{API}/api/v1/namespaces/{NS}/configmaps"
    async with _cliente() as c:
        crear = "resourceVersion" not in cm["metadata"]
        async with (c.post(url, json=cm) if crear else c.put(f"{url}/{nombre}", json=cm)) as r:
            if r.status == 409:
                return False
            if r.status >= 300:
                raise RuntimeError(f"escribir configmap {nombre}: {r.status} {(await r.text())[:300]}")
    return True

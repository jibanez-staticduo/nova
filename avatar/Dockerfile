# nova-avatar (INFRA-1277): Ditto TensorRT (antgroup/ditto-talkinghead, código Apache-2.0) con los motores
# precompilados para Ampere o posterior (la RTX 3080 Ti del nodo ubuntu). Python 3.11: TensorRT 8.6.1 (los motores son
# de esa versión) no tiene ruedas para más y pillow 13 (sin CVE) pide al menos esa; numpy 1 porque Ditto lo pide. La
# ruta TensorRT usa torch solo en CPU (el calendario de la difusión): va el torch de CPU y la GPU la llevan TensorRT y
# sus librerías nvidia-*. Sin el metapaquete `tensorrt` (un sdist que instala sus ruedas con pip y falla al aislarse):
# su único fichero, el `tensorrt/__init__.py` que reexporta tensorrt_bindings, se escribe aquí.
# Ojo, licencia: los pesos de InsightFace que trae Ditto (det_10g, 2d106det) son de uso no comercial: valen para uso
# interno; si Nova se vende, hay que cambiar el detector antes.
# Base fijada por digest (INFRA-1475, INFRA-538 C3): crane digest python:3.11-slim-bookworm, 2026-11-28.
# DGX-1948: refresco del digest (antes 2026-11-20) — el base llevaba libpam/libzstd con CVEs HIGH ya corregidos
# (CVE-2025-6020, CVE-2026-124851) y el gate Trivy del release bloqueaba la publicación; el digest nuevo trae el
# índice apt al día y, al cambiar el FROM, invalida la capa cacheada del `apt-get upgrade`.
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
ARG DITTO_REV=c3e47eee2e626500017a0556b470d6d4182f85e8
ARG PESOS_REV=e4a2f60328ee7c32af585ac4b3cce299e4c8e254
# PYTHONDONTWRITEBYTECODE (INFRA-1475, C1): sin él pip escribe __pycache__ en las
# capas nuevas (solo torch ocupa cien y pico MB de bytecode), que es justo lo que
# rechaza la verificación de capas de INFRA-538.
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
# EGL/GLES/GL: los pide mediapipe al importarse (Ditto lo importa aunque la ruta TensorRT no lo use)
# Fijar versiones de apt contra un repo bookworm que rota rompe el build (patrón INFRA-538 H1).
# hadolint ignore=DL3008
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends libegl1 libgles2 libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
# pip y setuptools sin fijar a propósito: pip se desinstala al final del fichero y
# setuptools lleva su suelo en el paso siguiente (>=78.1.1).
# hadolint ignore=DL3013
RUN pip install --upgrade pip setuptools wheel==0.46.2 \
    && pip install --extra-index-url https://download.pytorch.org/whl/cpu torch==2.10.0+cpu \
    && pip install --extra-index-url https://pypi.nvidia.com tensorrt-bindings==8.6.1 \
      tensorrt-libs==8.6.1 cuda-python==12.1.0 numpy==1.26.4 scipy==1.15.3 librosa==0.11.0 \
      opencv-python-headless==4.10.0.84 mediapipe==1.2.2 scikit-image==0.25.2 imageio==2.38.0 \
      imageio-ffmpeg==0.8.1 filetype==1.2.0 einops==0.8.2 Cython==3.3.1 onnxruntime==1.23.2 \
      nvidia-cudnn-cu12==8.9.7.29 aiohttp==3.14.4 huggingface_hub==2.4.0 tqdm==4.67.1 \
      pillow==13.0.0 filelock==4.2.1 \
    && pip install "setuptools>=78.1.1" \
    && d=/usr/local/lib/python3.11/site-packages/tensorrt && mkdir "$d" \
    && printf 'from tensorrt_bindings import *\nfrom tensorrt_bindings import __version__\n' > "$d/__init__.py"
# Código y motores fijados; gcc solo para compilar aquí la mezcla en Cython de Ditto (core/utils/blend, pyximport):
# en el pod la raíz es de solo lectura y ya no se recompila.
ENV HOME=/opt/home
# Un solo RUN a propósito: git/gcc se purgan dentro de la misma capa y no quedan en la
# imagen (multi-stage no aportaría aquí). El cd es parte de esa cadena (pyximport compila
# en el cwd). Fijar versiones de apt: ver nota arriba.
# hadolint ignore=DL3008,DL3003
RUN apt-get update && apt-get install -y --no-install-recommends git gcc libc6-dev \
    && git clone -q https://github.com/antgroup/ditto-talkinghead /opt/ditto && git -C /opt/ditto checkout -q ${DITTO_REV} \
    && rm -rf /opt/ditto/.git \
    && hf download digital-avatar/ditto-talkinghead --revision ${PESOS_REV} --local-dir /opt/ditto/checkpoints \
         --include "ditto_trt_Ampere_Plus/*.engine" --include "ditto_cfg/v0.4_hubert_cfg_trt_online.pkl" \
    && rm -rf /opt/ditto/checkpoints/.cache \
    && test -f /opt/ditto/checkpoints/ditto_trt_Ampere_Plus/warp_network_fp16.engine \
    && mkdir -p /opt/home && cd /opt/ditto && python -c "import core.utils.blend" && chmod -R a+rX /opt/home \
    && apt-get purge -y git gcc libc6-dev && apt-get autoremove -y --purge && rm -rf /var/lib/apt/lists/* \
    && pip uninstall -y pip && rm -rf /usr/local/lib/python3.11/ensurepip/_bundled
# fuera pip (y las ruedas de ensurepip): en el pod no se instala nada y su pkg_resources vendorizado es un CVE
# numba (librosa) cachea en /tmp: la raíz del pod es de solo lectura. TensorRT escribe y carga en /tmp su librería
# de plugins: /tmp tiene que permitir ejecutar (el emptyDir del pod lo permite; el tmpfs de docker, con :exec).
# TensorRT 8.6 carga cuDNN 8 por nombre (libcudnn.so.8): el de la rueda nvidia-cudnn-cu12. ORT va en CPU: Ditto
# solo lo importa (la ruta TensorRT no lo usa).
ENV NUMBA_CACHE_DIR=/tmp/numba TQDM_DISABLE=1 \
    LD_LIBRARY_PATH=/usr/local/lib/python3.11/site-packages/nvidia/cudnn/lib:/usr/local/lib/python3.11/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.11/site-packages/nvidia/cuda_runtime/lib
COPY caras /opt/caras
COPY ditto.py servidor.py /opt/avatar/
# zlib1g (DGX-2052): CVE-2026-85091 HIGH, corregido en 1:1.2.13.dfsg-1+deb12u1. Va al final para no invalidar las
# capas caras (torch/TensorRT): la capa de apt de arriba se cacheaba con el mismo FROM y dejaba el zlib viejo.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends zlib1g && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/avatar
USER 1000
EXPOSE 8090
CMD ["python", "-u", "servidor.py"]

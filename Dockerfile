# Servicio Nova: API de sesiones + websocket de los adaptadores + motor de turnos (sin modelos: STT, TTS y LLM
# son servicios del clúster).
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt /app/requirements.txt
# upgrade: la puerta Trivy de la release bloquea HIGH con arreglo publicado (zlib1g, 09-11)
# openssl (DGX-2073): CVE-2026-107494 y CVE-2026-124709 HIGH en libssl3t64/openssl/openssl-provider-legacy
# 3.5.9-1~deb13u1, corregidos en 3.5.10-1~deb13u1. La capa `apt-get upgrade` se cachea con el mismo FROM y dejaba el
# openssl viejo (el mismo trap de zlib1g, DGX-2052); nombrar los paquetes fuerza la capa nueva y fija el arreglo.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends openssl libssl3t64 openssl-provider-legacy && rm -rf /var/lib/apt/lists/*
RUN pip install -r /app/requirements.txt && useradd -u 1000 -m nova
COPY nova /app/nova
# semilla de los perfiles: solo se copia si el ConfigMap nova-perfiles no existe (nova/perfiles.py)
COPY k8s/base/perfiles /app/perfiles
WORKDIR /app
USER 1000
EXPOSE 8080
CMD ["python", "-m", "nova.app"]

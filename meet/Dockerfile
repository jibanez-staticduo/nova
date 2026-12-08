# Bot de reunión: Chrome for Testing NO automatizado + la extensión ext/ (pilota la página y pone la cámara del avatar) + PulseAudio
# con micrófono y altavoz virtuales + puente.py, que lleva ese audio al motor. Chrome for Testing y no Chrome: es el
# que aún acepta --load-extension.
FROM debian:trixie-slim
ARG CHROME_VERSION=157.0.8103.38
# openssl (DGX-2073): CVE-2026-107494 y CVE-2026-124709 HIGH en libssl3t64/openssl/openssl-provider-legacy
# 3.5.9-1~deb13u1, corregidos en 3.5.10-1~deb13u1. Se nombran para forzar la capa nueva (la `apt-get upgrade` se
# cacheaba con el mismo FROM y dejaba el openssl viejo, el mismo trap de zlib1g, DGX-2052).
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
      ca-certificates curl unzip openssl libssl3t64 openssl-provider-legacy libcares2 pulseaudio python3-aiohttp xvfb x11vnc novnc websockify fonts-liberation libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 \
      libatspi2.0-0t64 libcairo2 libcups2t64 libcurl4t64 libdbus-1-3 libexpat1 libgbm1 libglib2.0-0t64 libgtk-3-0t64 libnspr4 \
      libnss3 libpango-1.0-0 libudev1 libvulkan1 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 \
      libxkbcommon0 libxrandr2 xdg-utils \
    && curl -fsSL -o /tmp/c.zip "https://storage.googleapis.com/chrome-for-testing-public/${CHROME_VERSION}/linux64/chrome-linux64.zip" \
    && unzip -q /tmp/c.zip -d /opt && rm /tmp/c.zip && apt-get purge -y unzip && rm -rf /var/lib/apt/lists/* \
    && useradd -u 1000 -m bot
COPY ext /opt/ext
COPY avatar /opt/avatar
COPY puente.py /opt/puente.py
COPY entrypoint.sh /entrypoint.sh
USER 1000
ENV HOME=/tmp XDG_RUNTIME_DIR=/tmp/xdg
ENTRYPOINT ["/entrypoint.sh"]

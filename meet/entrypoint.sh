#!/bin/bash
# Dos modos:
# - reunión (por defecto): entra en $URL con la sesión de Google de Nova. Meet usa dispositivos de audio normales
#   de PulseAudio: oye por el sink «nulo» y habla por la fuente «microfono» (el monitor del sink «micro»).
#   puente.py lleva ese audio al motor ($NOVA_WS) y la extensión, que pilota la página y pone la cámara del avatar, le habla por
#   ws://127.0.0.1:8772 (a 127.0.0.1 Chrome deja desde https).
# - MODO=login: Chrome sobre el perfil persistente de la cuenta ($PERFIL) y una pantalla noVNC en 127.0.0.1:6080 para
#   iniciar sesión a mano una vez (kubectl port-forward). Meet rechaza a invitados anónimos desde una IP de
#   datacenter (6 de 11 entradas en atlantic el 09-11; 19 de 20 desde la IP de casa): con sesión no es anónima.
set -eu
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
# Xvfb directo y no xvfb-run: como PID 1 del contenedor, xvfb-run se queda esperando la señal de Xvfb y nunca
# lanza Chrome (v0.1.9). Con ventana y no headless: así corren los bots de Meet que funcionan (Attendee, Vexa).
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
for _ in $(seq 40); do [ -S /tmp/.X11-unix/X99 ] && break; sleep 0.25; done
export DISPLAY=:99
# --no-sandbox: el pod no da user namespaces; el aislamiento es el del contenedor (no root, sin capabilities).
# --password-store=basic: las cookies se cifran con una clave fija y el perfil sirve en cualquier pod.
CHROME=(/opt/chrome-linux64/chrome --no-sandbox --password-store=basic --no-first-run --no-default-browser-check
        --lang=en-US --window-size=1280,800)

if [ "${MODO:-reunion}" = login ]; then
  PERFIL="${PERFIL:-/perfil/chrome}"  # la carpeta de Chrome de la cuenta (INFRA-1390)
  mkdir -p "$PERFIL" && rm -f "$PERFIL"/Singleton*
  x11vnc -display :99 -localhost -rfbport 5900 -forever -shared -nopw -quiet &
  websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 &
  # el puerto CDP permite repetir el login sin noVNC (kubectl port-forward 9222), p. ej. con el TOTP de
  # 1Password; en 127.0.0.1 por defecto, así que no se expone
  exec "${CHROME[@]}" --user-data-dir="$PERFIL" --remote-debugging-port=9222 "https://accounts.google.com/"
fi

pulseaudio -n --daemonize=yes --exit-idle-time=-1 --use-pid-file=no -L module-native-protocol-unix \
  -L "module-null-sink sink_name=nulo" -L "module-null-sink sink_name=micro" \
  -L "module-remap-source master=micro.monitor source_name=microfono"
export PULSE_SERVER="unix:$XDG_RUNTIME_DIR/pulse/native"
for _ in $(seq 20); do pactl info >/dev/null 2>&1 && break; sleep 0.25; done
pactl set-default-sink nulo && pactl set-default-source microfono
python3 /opt/puente.py &
# Copia del perfil con la sesión: cada reunión escribe en la suya y el volumen solo lo cambia el login.
# La cuenta la elige el control (INFRA-1390); sin PERFIL, el perfil de siempre.
PERFIL="${PERFIL:-/perfil/chrome}"
mkdir -p /tmp/perfil
[ -d "$PERFIL" ] && cp -a "$PERFIL"/. /tmp/perfil/ && rm -f /tmp/perfil/Singleton*
# Sin --use-fake-device-for-media-stream (falsearía también el micro): el audio es de PulseAudio y la cámara la pone
# ext/avatar.js con un canvas.
# Sin URL, la sala la crea Nova: Meet asigna un código a /new y la extensión lo devuelve al motor.
exec "${CHROME[@]}" --user-data-dir=/tmp/perfil --load-extension=/opt/ext --use-fake-ui-for-media-stream \
  --autoplay-policy=no-user-gesture-required \
  --disable-features=LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests \
  "${URL:-https://meet.google.com/new}#bot=$NOMBRE&ws=$WS"

# Nova — arquitectura

Un motor de turnos en el clúster y N adaptadores de plataforma que hablan con él por un websocket (contrato v1.1).
El motor no sabe si el audio viene de Google Meet o de un teléfono. Veredicto de company-architect del 08 y el 09-11-2026
(épica INFRA-1219; la comparativa de cerebros es INFRA-1221). Nodo: `ubuntu`, el x86 de la LAN (Dani, 09-11), no atlantic:
al lado de stt-turbo, LiteLLM y omnivoice-tts, a ~5 ms en vez de ~60 ms por petición desde OVH, y Meet sale por la IP
de casa, no por la de datacenter que Google rechaza. Los Sparks no: son arm64 y con `llm-tp` no les cabe nada más.

```
 reunión:  Chrome (pod nova-meet-<id>, ubuntu)   ─ext/bot.js─┐
 llamada:  nova-telefono (x86, Bluetooth HFP + oFono) ───────┤ ws /ws/<id> (v1.1)
                                                             ▼
             nova (Deployment, ubuntu):   control /sesiones · motor de turnos · cerebro
                                                             │
             LiteLLM key nova: stt-turbo (→ mac-casa) y LLM (residente -30 → Alibaba a 0,9 s) · omnivoice-tts (llm)
```

## Módulos

| Módulo | Dónde | Qué hace |
|---|---|---|
| Adaptador Meet | `meet/` (imagen `nova-meet`, un pod por reunión) | Chrome for Testing **no automatizado** (Meet rechaza a invitados por CDP) y **con ventana bajo Xvfb** (a uno headless lo rechaza a menudo) con dispositivos de audio normales de PulseAudio: oye por el sink `nulo` y habla por la fuente `microfono` (monitor del sink `micro`). `puente.py` es el adaptador del contrato v1.1: lleva ese audio al motor y emite `rtp` con lo que de verdad se oye. La extensión MV3 `ext/` pilota la página (entra, avisa, «Leave call») y pone la cámara. Sustituir `getUserMedia` y engancharse a `RTCPeerConnection` dejaba mudo al cliente de Meet en ~la mitad de las sesiones (09-11, igual en macOS y en atlantic, sin carga ni con ventana). **Cámara** (INFRA-1246): `ext/avatar.js` dibuja un robot 2D (`meet/avatar/`, fotogramas de ChatGPT) en un canvas y lo entrega como pista de vídeo envolviendo `getUserMedia` SOLO para vídeo: el audio sigue yendo al nativo y `RTCPeerConnection` no se toca. La boca sigue el nivel de lo que suena por el micro (`puente.py` lee `micro.monitor`, no lo que baja del motor, que llega por frases enteras). Ni `--use-file-for-fake-video-capture` (bucle, sin canal vivo, y su `--use-fake-device…` falsea el micro) ni `v4l2loopback` (módulo en el host y device al pod) para algo cosmético. |
| Avatar realista | `avatar/` (imagen `nova-avatar`, Deployment en el nodo `ubuntu`) | La cara de Nova en Meet (INFRA-1277), solo si la reunión la pide con `avatar: "3d"` en `POST /sesiones` (INFRA-1286; por defecto `2d`, el robot, y el pod ni recibe `NOVA_AVATAR_WS`): Ditto TensorRT (motores Ampere+, 27-30 fps en la RTX 3080 Ti). `puente.py` le manda cada frase, retiene la voz hasta el primer fotograma (≈0,3 s más en la primera frase de cada respuesta) y baja los JPEG a `ext/avatar.js` al compás de la voz, sobre el mismo canvas de la cámara del robot. **Una reunión a la vez**: la tarjeta da 25 fps para una cara, no para dos; la segunda recibe 4403 y se queda con el robot. Residente del árbitro (pool `rtx`, `exclusive-only`): un acquire exclusivo de la RTX lo escala a 0 y la reunión sigue con el robot sin cortar la voz (no vuelve a la cara hasta la siguiente reunión). La VRAM (~2,7 GiB) solo se ocupa con reuniones: el proceso de Ditto se carga con la primera y se mata tras 5 min sin ninguna, porque ComfyUI vive en la misma tarjeta con `--reserve-vram 5.5`. En reposo la cara está quieta (la foto); la base en vídeo (fondo que se mueve, medida en el PoC a 24-26 fps) queda para después. Descartados: el Mac (4 fps en MPS), los Sparks (sin motores para GB10) y un sidecar por pod de reunión (N × 2,7 GiB). Licencia: los pesos InsightFace de Ditto son de uso no comercial; si Nova se vende, cambiar el detector. |
| Sesión de Google | PVC `nova-perfil` (`longhorn-encrypted`) + pod `nova-login` (`POST /perfil/login`) | Nova entra en Meet con sesión iniciada. Google pide cuenta para entrar a una llamada de vídeo (medido el 11-11): el anónimo no entra en ninguna sala — en una con sala de espera se queda esperando admisión y en una abierta recibe «You can't join this video call». El login se hace a mano una vez por noVNC (`kubectl port-forward -n nova pod/nova-login 6080`) y hay una carpeta por cuenta de Google en el volumen (`/perfil/cuentas/<cuenta>`, INFRA-1390; `POST /perfil/login {"cuenta": ...}` y `POST /sesiones {"cuenta": ...}` elige con cuál entra cada reunión, `cuenta-nova@example.com` por defecto); hay un volumen cifrado por cuenta (`nova-perfil` para `cuenta-nova@example.com`, `nova-perfil-demo` para la segunda, `kube.pvc_de`; INFRA-1453): el de LUKS se abre una sola vez, y así dos Novas corren a la vez, una por cuenta — repetir la cuenta responde 409. El perfil queda en el volumen cifrado y cada pod de reunión lo copia a su /tmp (`--password-store=basic` para que las cookies sirvan en cualquier pod). **El PVC está vacío (medido el 11-11): los pods arrancan anónimos** — sin login no hay smoke ni Meet (README «Smoke»). |
| Adaptador teléfono | x86, `x86-host-runtime` (`libexec/nova-telefono.py`, unidad `systemd --user`) | No corre en el clúster: necesita la radio Bluetooth física, el PulseAudio de la sesión de usuario y el D-Bus de sistema con oFono, y no hay precedente de montar `/run/dbus` y el socket de Pulse en un pod. Es cliente: conecta al motor. |
| Motor | `nova/motor.py` | VAD por energía (480 ms = fin de frase, transcripción adelantada a 240 ms), disparador por nombre y seguimiento de 8 s (en llamadas no hace falta el nombre), interrupción a 640 ms de voz encima o con «para/espera», asentimientos ignorados, respuesta frase a frase. Guardarraíles de sesión: se presenta como inteligencia artificial en la primera frase (AI Act art. 50), TTL, cuelga a los 30 s sin audio en llamadas, nunca reconecta. |
| Perfiles | `nova/perfiles.py`, ConfigMap vivo `nova-perfiles` | Un YAML por perfil: nombre (con él se presenta y lo llaman), voz, idioma inicial, `soul` (el prompt de sistema: rol y forma de hablar) y presentación por idioma. Los escribe solo la API `GET/PUT/DELETE /perfiles` (el panel del DGX dashboard es su proxy), que valida al escribir; un perfil cuya presentación no diga que es una IA no se guarda. El ConfigMap no lo gestiona ArgoCD (git `k8s/base/perfiles/` es la semilla de la imagen, copiada al arrancar si no existe) y se lee por API con caché de 5 s: un cambio vale para las sesiones nuevas sin reiniciar. Patrón de la casa para config editable desde el panel (`model-routing`, `gpu-arbiter-state`; architect 10-11, INFRA-1250). |
| Cerebro | `nova/cerebros.py`, `nova/cli.py`, `nova/cerebrod.py` | `CerebroCadena` (`turnos="engine"`): STT → LLM en streaming → TTS. La costura deja sitio a un cerebro voz a voz (`turnos="proveedor"`, INFRA-1221) que cede los turnos al proveedor, y a `cli.CerebroCLI` (INFRA-1382), que cambia solo el «pensar» por un proceso del CLI de Claude con sus herramientas. En modo agente el CLI no corre en el motor: corre en el pod `nova-cerebro-<sesión>` (`cerebrod.py`, `POST /pensar`), y `cli.CerebroRemoto` es la punta que queda en el motor — ahí siguen el oído, la boca y la carrera rápida. |
| Guard | `nova/guardia.py` | El puerto 3030 del motor y lo único a lo que el pod del cerebro tiene ruta: `POST /cerebro/{id}/mcp` da las herramientas de *esa* sesión (bearer = id de sesión) y `POST /v1/messages` es el relay del LLM, para que el pod no lleve la key de LiteLLM. Antes de reenviar una de las tres escrituras de Jira anuncia en voz el resumen determinista y espera el «sí» de `Sesion.confirmar`. No está en el CLI porque en `claude -p` no emite ninguna petición de permisos (medido 15-11); lo que lo hace inviolable es `k8s/base/network-cerebro.yaml`, no su código. |
| Control | `nova/app.py`, `nova/kube.py` | API `/sesiones` y el ciclo de vida: crea el pod de reunión (y el del cerebro + su servicio headless en modo agente) con su ServiceAccount (RBAC: pods y services del ns `nova`), los borra al terminar, TTL (`activeDeadlineSeconds` de red), y el bot sale solo si el websocket cae más de 5 s. |

## Contrato v1.1 (`nova/contrato.py`)

- Alambre fijo: el adaptador manda PCM int16 mono 48 kHz y recibe float32 mono 24 kHz. **Remuestrea el adaptador**,
  nunca el motor (los umbrales del VAD están medidos a esas tasas).
- Primer mensaje: `{evento: hola, tipo: reunion|llamada, audio_in: {codec, rate, channels}, audio_out: {...}}`. Si
  no coincide con el alambre, el motor cierra la conexión (4400): sin deriva silenciosa.
- Eventos del adaptador: `conectado, microfono, pista_remota, conexion, pidiendo_entrar, dentro, rtp, fuera,
  rechazado` y, en llamadas, `llamada {estado: marcando|sonando|contestada|colgada|entrante, numero?, motivo?}`.
- Órdenes del motor: `callar` (corta el audio en cola), `salir` (cuelga la reunión), `colgar` (cuelga la llamada),
  `ajuste {avatar: 2d|3d, cara}` (INFRA-1320: cambia el vídeo con la sesión dentro; la llamada no la recibe).
  No hay orden `marcar`: marcar es una admisión del control.
- v1 (prototipo) → v1.1: solo se añadió (`hola`, `llamada`, `colgar`, `ajuste`); nada se renombró. Un adaptador que
  no conozca `ajuste` la ignora y sigue con su vídeo: el contrato sigue siendo v1.1.

## Decisiones

- **STT por LiteLLM** (alias `stt-turbo`, key `nova`; INFRA-1243, Dani 09-11): `stt-turbo` vive en la RTX del
  x86 y el árbitro lo desaloja mientras corre ComfyUI (`wl_comfyui-rtx`); el Router cae entonces a `stt-turbo-mac`,
  el mismo whisper-large-v3-turbo en MLX en mac-casa (dgx-infra `services/mac-casa-ia-respaldo`). Con mac-casa
  dormido el respaldo agota su timeout y Nova no oye, como antes.
- **TTS directo** a `omnivoice-tts` (`llm`), no por LiteLLM: el mismo backend que el alias `tts-1`, sin un salto más
  por frase. El LLM va por LiteLLM (key `nova`, prioridad -30, salto a `alibaba-q38-flash` sin primer token en
  0,9 s, `reasoning_effort: low`: sin él falla 347×29).
- Descartado: modelos voz a voz abiertos como cerebro único (PersonaPlex, Realtime-Venus: sin castellano, medido),
  Android rooteado, seguir en el Mac, terceros de pago (Recall.ai).

## Copia de seguridad del perfil (SC-6248)

Los dos PVCs de perfil (`nova-perfil`, `nova-perfil-demo`, SC `longhorn-encrypted`) los montan pods
efímeros (`nova-login`, los de reunión) y el resto del tiempo están desmontados. Velero no puede copiar su contenido:
el data mover clona el PVC en el ns `velero` y la SC pide un Secret llamado `${pvc.name}` que el clon no recibe
(el DataUpload muere en «timeout on preparing data upload», medido dos domingos), y a la hora del backup kopia
tampoco los ve. La etiqueta `velero.pocharlies.io/skip-data-copy` (SC-6246, regla hermana en k8s-infra) quita la
copia de contenido; los manifiestos siguen copiándose. **No** se quita: el problema del clon es estructural
(el nombre del clon lleva sufijo aleatorio, no hay forma de pre-crear su Secret).

La copia real es Longhorn: los PVCs traen `recurring-job.longhorn.io/source=enabled` y
`recurring-job-group.longhorn.io/daily-backup=enabled` (los labels del PVC se sincronizan al Volume), y el
RecurringJob `daily-backup` (dgx-infra `k8s/apps/longhorn-backup`, cron 01:00 UTC, retain 14) los respalda en el
target S3 de OVH (`s3://longhorn-backups-pocharlies@sbg/`). El backup de un volumen cifrado es ciphertext LUKS:
fuera del clúster no hay nunca perfil en claro, y restaurar exige la misma clave que materializa el ExternalSecret
(item `nova-perfil-crypto` de 1Password). Para que el cron funcione con el volumen desmontado hace falta el Setting
`allow-recurring-job-while-volume-detached=true` (dgx-infra, `setting-allow-detached-recurring.yaml`): sin él el job
se salta en silencio. Al entrar en el grupo `daily-backup` el volumen deja el grupo `default` (snapshots locales de
las 02:00): la copia diaria fuera del clúster los sustituye.

Restauración (criterio: restaurable con la clave LUKS):

1. `kubectl -n longhorn-system get backups.longhorn.io -o custom-columns=NAME:.metadata.name,VOL:.status.volumeName,STATE:.status.state`
   — elegir el `backup-<id>` del volumen (`pvc-bc5ba1a9…` = `nova-perfil`, `pvc-551ae7a8…` = la segunda cuenta).
2. Un StorageClass copia de `longhorn-encrypted` (mismos parámetros, mismo `${pvc.name}`) con el añadido
   `fromBackup: "s3://longhorn-backups-pocharlies@sbg/<volumen>/<backup-id>?volume=<volumen>&backup=<backup-id>"`
   (el mutador de Longhorn v1.13 rechaza la URL sin los query params `volume` y `backup` — medido en el drill del
   23-11, SC-6424), y un PVC con el nombre del Secret (`nova-perfil`…, en el ns donde el ExternalSecret lo
   materializa; para un drill, en `restore-drill` con su ExternalSecret apuntando al mismo item).
3. Montar el PVC restaurado en un pod efímero y comprobar el perfil antes de devolver el despliegue.

Descartado (medido, SC-6246/SC-6248): data mover de velero (el clon no recibe el Secret), montar el perfil en un
despliegue estable para kopia (choca con el diseño: LUKS se abre una vez y dos reuniones a la vez = dos PVCs), y
CronJob propio que monte y copie (copiaría el perfil en claro fuera; el backup de Longhorn lo mantiene cifrado).

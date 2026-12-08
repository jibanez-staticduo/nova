# k8s-nova-pocharlies — Nova, agente de voz para reuniones y llamadas

Nova entra en una reunión de Google Meet o atiende una llamada de teléfono, escucha, contesta con el LLM de la casa,
se deja interrumpir y no se corta con un «ajá». Diseño: [ARCHITECTURE.md](ARCHITECTURE.md). Épicas INFRA-1219 y
INFRA-1221.

| Ruta | Qué es |
|---|---|
| `nova/` | Servicio: API `/sesiones`, websocket de adaptadores (contrato v1.1), motor de turnos y cerebro. |
| `meet/` | Imagen del bot de reunión: Chrome for Testing + extensión `ext/` (pilota la página y pone la cámara del avatar) + PulseAudio + `puente.py` (audio ↔ motor). |
| `k8s/base/perfiles/` | Semilla de los perfiles de Nova (nombre, voz, idioma, soul, presentación): va en la imagen y solo se usa si no existe el ConfigMap vivo `nova-perfiles`. Los perfiles se editan desde el panel de Nova del DGX dashboard (API `/perfiles`); editar estos YAML no cambia nada desplegado. |
| `k8s/` | Kustomize (ns `nova`, nodo `ubuntu`, el x86 de la LAN). Application en k8s-gitops-pocharlies. |
| `tests/` | El motor con un cerebro falso: turnos, interrupción, asentimientos, contrato. |
| `scripts/smoke.py` | Smoke bot contra bot en una reunión real: `python scripts/smoke.py <url-meet> 10`. |

Uso (desde el clúster):

```sh
curl -s -XPOST nova.nova.svc:8080/sesiones -d '{"tipo":"reunion","destino":"https://meet.google.com/xxx-xxxx-xxx"}'
# sin destino (o destino "nueva"), la sala la crea Nova: Chrome abre meet.google.com/new y el código asignado sale
# en GET /sesiones y en GET /sesiones/<id>/estado (y como evento `sala`)
curl -s -XPOST nova.nova.svc:8080/sesiones -d '{"tipo":"reunion"}'
# todos los campos (los que faltan salen del perfil): persona, nombre, voz, idioma (es|en|ru), modelo, herramientas,
# objetivo, ttl_s y avatar (2d = robot, por defecto | 3d = cara realista); en modo agente además modo y ruta
curl -s -XPOST nova.nova.svc:8080/sesiones -d '{"tipo":"reunion","destino":"https://meet.google.com/xxx-xxxx-xxx","avatar":"3d","objetivo":"Cerrar el precio del lote 7"}'
curl -s nova.nova.svc:8080/sesiones/<id>/estado
curl -s -XDELETE nova.nova.svc:8080/sesiones/<id>
```

Lo medido con el prototipo de mac-casa (05-08/11): fin de pregunta → voz 2,3–2,9 s con el residente, 3,8–5 s con
salto a Alibaba; en macOS, 30–50 % de sesiones de Meet mudas (CoreAudio), de ahí el pod Linux.

## Modo agente (INFRA-1382, apagado)

`{"modo":"agente"}` en `POST /sesiones` (reuniones) pone debajo un Claude CLI de verdad: el bot piensa con él y puede
escribir en Jira —comentar, editar un comentario, crear un ticket— **solo tras confirmarlo Dani en voz alta en la
misma reunión**. El CLI vive en su pod (`nova-cerebro-<id>`), sin secretos ni ServiceAccount, y lo único a lo que puede
hablar es al guard del motor (puerto 3030), que es donde está el gate.

Está apagado con `NOVA_MODO_AGENTE=0`. Para encenderlo hacen falta, en este orden: el grant de las tres escrituras en
el gateway y la escritura real verificada como `jira-agent-nova` (security, INFRA-1386), el pin de la imagen
`nova-cerebro` en `k8s/overlays/prod` y una pasada en Meet real. `ruta: claude` (cuenta directa) sale en su propia PR.

## Smoke (bot contra bot)

`python scripts/smoke.py <sala> [N]` con `kubectl port-forward -n nova svc/nova 8080`. El control acepta la persona
`probador` y el `guion` con `NOVA_PROBADOR=1` (puesta en el deploy, INFRA-1245).

Qué sala vale y cómo se crea (medido el 11-11):

- **Con sesión de Google en `nova-perfil` y sala propia sin sala de espera.** Para una pasada sola, Nova crea la sala
  con `{"tipo":"reunion"}` (Chrome abre `/new` y devuelve el código); esa sala se agota si queda vacía. Para un smoke
  repetido, la sala la crea una vez la cuenta de
  Nova como **evento de calendario recurrente** (p. ej. diario) con acceso «Cualquiera con el enlace»: el anfitrión
  nunca espera admisión y el código es estable entre pasadas. Nova y el
  probador entran con la misma sesión → los dos como anfitrión.
- **Ojo con «Cualquiera con el enlace»: crear el evento por API deja el Meet en «Trusted»** (entran sin pedir solo los
  de la organización o los invitados; una cuenta ajena ve «Ask to join», medido 16-11 con `oef-nqbp-sza`). Se pone
  dentro de la reunión: ⋮ → **Host controls → Meeting access type → Open** (aplica a las instancias futuras de la serie).
- Sin sesión no hay sala que valga: Meet no deja entrar anónimos (desde 2024 pide cuenta de Google para una llamada de
  vídeo). Medido el 11-11: en sala ajena con sala de espera (`bpw-xkrh-rvf`) el bot se queda en «Please wait until a
  meeting host brings you into the call» sin nadie que admita; en una instantánea abierta (`ypo-evcg-fja`) responde
  «You can't join this video call — No one can join a meeting unless invited or admitted by the host» (el `rechazado`).
- Puesta a punto (una vez por cuenta, hace falta una persona con ella): `POST /perfil/login {"cuenta": ...}` →
  `kubectl port-forward -n nova pod/nova-login 6080` → noVNC → iniciar sesión y crear ahí el evento recurrente.
  Anotar el código de sala aquí mismo. Cada cuenta tiene su carpeta en el PVC (`/perfil/cuentas/<cuenta>`), y la
  sesión de Meet la elige al lanzarla: `POST /sesiones {..., "cuenta": "cuenta-secundaria@example.com"}`. **Dos Novas a la vez
  piden dos cuentas**, una por volumen: el cifrado de LUKS se abre una sola vez, así que dos pods sobre el mismo PVC
  no montan; repetir una cuenta que ya está en una reunión responde 409.
- **Sala de smoke: `meet.google.com/hwn-exgj-tdy`** — evento «Smoke Nova Meet», diario 10:00–10:15, creado el 15-11
  (INFRA-1381) en el calendario de la cuenta de Nova (`cuenta-nova@example.com`). Código estable mientras el evento exista; si se
  borra el evento, hay que repetir la puesta a punto y actualizar esta línea.
  **Está en Open desde el 25-11** (INFRA-1245): se puso desde Host controls dentro de la reunión, no por API —crearla
  por API deja el Meet en Trusted—, así que una cuenta de otra organización ya no ve «Ask to join». El bot de fuera
  necesita de todos modos su sesión de Google en su PVC: sin ella Meet responde «You can't join this video call»
  (`rechazado`, medido 25-11 con `cuenta-secundaria@example.com`, cuyo perfil estaba desconectado).

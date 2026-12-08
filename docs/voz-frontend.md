# Frontend de voz común: speech-to-speech con el cerebro de cada programa

DGX-1886. Nova, Jarvis y Hermes hablan por el mismo frontend full duplex
[huggingface/speech-to-speech](https://github.com/huggingface/speech-to-speech) v1.1.0 (VAD Silero +
endpointing + barge-in + AEC + protocolo OpenAI Realtime). El frontend hace **audio** (STT, TTS, VAD,
barge-in); el **cerebro** de cada programa responde texto. Se adopta entero, sin fork.

## El seam

El cerebro del frontend es un backend OpenAI-compatible configurable:

```
speech-to-speech serve --llm_backend chat-completions \
  --responses_api_base_url <URL-del-cerebro>/v1 --responses_api_api_key <KEY> --model_name <modelo>
```

STT y TTS son remotos (no GPU local del x86, nada en los Sparks):
`--stt openai --openai_stt_base_url http://stt-turbo.llm.svc.cluster.local:8000/v1 --openai_stt_model openai/whisper-large-v3 --openai_stt_language es`
`--tts openai --openai_tts_base_url http://omnivoice-tts-gpu.llm.svc.cluster.local:8000/v1 --openai_tts_model omnivoice --openai_tts_voice daniel_clean_16s --openai_tts_response_format pcm --openai_tts_sample_rate 24000 --openai_tts_stream true`

El x86 (nodo k3s) resuelve `*.svc.cluster.local` y enruta a ClusterIP, así que el frontend corre como
proceso de host y alcanza los cerebros del clúster sin Service externo. (Llevarlo a dgx1 como carril es
otro PR.)

## Nova (cerebro = `cerebros`, modo lectura)

`nova/app.py` expone `POST /v1/chat/completions` (`# CONTRACT: nova.chat-completions.v1`): reusa
`CerebroCadena.frases` (el mismo seam que consume el motor Meet/teléfono), inyecta el soul del perfil
como system (+ `VOZ_ALTA`, AI Act art. 50) y emite cada frase como chunk SSE. `model` elige el perfil
(vacío = `nova`). **`caja=None` siempre**: modo lectura, sin herramientas de escritura que consentir.

El motor de reuniones/llamadas (`motor.turnos`) sigue su camino **paralelo** intacto: el gate de
consentimiento hablado, el name-trigger y el avatar viven ahí, no en esta facade. El modo agente por voz
(con gate) es un PR aplazado.

```
--responses_api_base_url http://nova.nova.svc.cluster.local:8080/v1 --model_name nova
```

## Jarvis / Hermes (cerebro = agente Hermes, perfil `jarvis`)

Cero código: el api_server OpenAI-compatible de Hermes ya sirve el perfil por `/p/<perfil>/v1`. Jarvis y
Hermes son el mismo agente (perfil `jarvis`). La key es la de 1Password `hermes-api-server/jarvis`.

```
--responses_api_base_url http://hermes-api.hermes.svc.cluster.local:8642/p/jarvis/v1 \
--responses_api_api_key <hermes-api-server/jarvis> --model_name hermes-agent
```

No hace falta tocar `values.yaml` (el perfil y el espejo `/p/jarvis` ya sirven). **El frontend NO debe
declarar `tools`** en su sesión Realtime: Jarvis ya corre sus herramientas por dentro; declararlas haría
que el frontend esperara `tool_calls` para ejecutarlas él (doble agente). Los eventos custom
`hermes.tool.progress`/`hermes.status` que emite Hermes a mitad de stream los descarta el SDK del frontend
(chunks sin `choices`) y no rompen la voz.

## Evidencia en vivo (26-11 Jarvis/Hermes, 27-11 Nova; frontend en x86)

Jarvis/Hermes (cerebro = agente Hermes perfil jarvis):
- Conversación real: STT «Hola Yarvis, ¿quién eres y qué puedes hacer?» → voz de Jarvis «Soy Jarvis, tu
  asistente de casa: puedo mirar el calendario y el correo, controlar las luces y los aparatos, generar
  imágenes y pasarle encargos a la empresa.» (8,96 s de audio; primer audio 2,2 s tras fin de turno).
- Turno con herramienta: «¿Qué eventos tengo en el calendario mañana?» → Jarvis consultó el calendario
  real: «Mañana, viernes veintisiete, no tienes nada… lo más cerca son dos cosas el lunes treinta a las
  nueve. Ojo: tu correo personal tiene el acceso al calendario caducado, hay que renovarlo.» (11,18 s).
- Barge-in: respuesta larga en curso → interrupción «Para, espera, no sigas contando» →
  `response.done status=cancelled`, la interrupción se transcribe y genera una respuesta nueva
  (`responses=['cancelled','completed']`).

Nova (cerebro = `CerebroCadena`, perfil `nova`, `caja=None`; imagen `nova:v0.1.43`
`sha256:87de7c9b63f597ff077803babc6d140de70d110c1497ddad72ae30fe59d9390c`, pod `nova-5d7c59f7d-w6pz6`,
frontend en x86 `:8767` → `http://nova.nova.svc.cluster.local:8080/v1`, 27-11):
- Fachada directa (no-stream): `POST /v1/chat/completions` → «Soy Nova, una inteligencia artificial que
  asiste en esta reunión.» (el soul del perfil + la ley AI Act, no el modelo del frontend).
- Conversación real: STT «Hola Noah, ¿quién eres y qué puedes hacer?» → voz de Nova «Soy Nova, una
  asistente de inteligencia artificial para reuniones, y puedo responder preguntas rápidas, resumir ideas
  y ayudarte a seguir la conversación.» (9,16 s de audio; primer audio 2,0 s tras fin de turno).
- Barge-in: respuesta en curso → interrupción «Para, espera, no sigas contando» →
  `response.done status=cancelled` (`cancel_seen=True`); en el servidor «speech during response:
  cancelled, queue flushed», TTS cancelado y la interrupción transcrita abre un turno nuevo.

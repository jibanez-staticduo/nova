#!/usr/bin/env python3
"""El CLI de mentira de los tests: lee el turno por stdin y reproduce el guion de `NOVA_CLI_GUION`.

Cada paso del guion es una línea de salida (ya en stream-json) o `{"s": 0.2}` para dormir. Con `NOVA_CLI_HIJO=1`
deja un hijo (`sleep 300`) y escribe su grupo de procesos en `NOVA_CLI_PGID`: es lo que comprueba el test del
barge-in (C7), que node deja hijos y hay que matar el grupo. Con `NOVA_CLI_SIGUE=1` no se cierra al acabar el
guion, como el CLI real tras un turno.
"""
import json
import os
import subprocess
import sys
import time

sys.stdin.readline()  # el CLI real no emite nada hasta que le llega el turno (medido 15-11)
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
if os.environ.get("NOVA_CLI_HIJO"):
    subprocess.Popen(["sleep", "300"])
    with open(os.environ["NOVA_CLI_PGID"], "w", encoding="utf-8") as f:
        f.write(str(os.getpgid(0)))
pasos = json.load(open(os.environ["NOVA_CLI_GUION"], encoding="utf-8"))
for paso in pasos:
    if "s" in paso:
        time.sleep(paso["s"])
    else:
        print(json.dumps(paso), flush=True)
if not pasos or pasos[-1].get("type") != "result":
    print(json.dumps({"type": "result", "is_error": False, "num_turns": 1}), flush=True)
while os.environ.get("NOVA_CLI_HIJO") or os.environ.get("NOVA_CLI_SIGUE"):
    time.sleep(0.05)  # el CLI real se queda vivo tras el `result` esperando el siguiente turno

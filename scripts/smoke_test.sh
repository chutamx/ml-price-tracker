#!/usr/bin/env bash
# Smoke test de la API contra un servidor en marcha (uvicorn o pywrangler dev).
# Uso: scripts/smoke_test.sh http://127.0.0.1:8000
set -euo pipefail
BASE="${1:?Uso: $0 <base_url>}"

json_get() { python3 -c "import sys, json; d = json.load(sys.stdin); print($1)"; }

# Se guarda la respuesta antes de buscar: con pipefail, `curl | grep -q` falla
# aleatoriamente (grep cierra el pipe al encontrar el texto y curl sale con SIGPIPE).
contains() { local body; body="$(curl -sf "$1")"; [[ "$body" == *"$2"* ]]; }
contains "$BASE/healthz" '"ok"'
contains "$BASE/" "ML Price Tracker"
contains "$BASE/api/meli/status" '"configured"'
contains "$BASE/api/me" '"access_enabled"'

verdict() { curl -sf -X POST "$BASE/api/demo/$1" | json_get "d['analysis']['verdict']"; }
[ "$(verdict fake_bf)" = "MARKETING / OFERTA INFLADA" ]
[ "$(verdict real_deal)" = "OFERTA REAL (MÍNIMO HISTÓRICO)" ]

[ "$(curl -sf "$BASE/api/products" | json_get 'len(d)')" = "2" ]
[ "$(curl -sf "$BASE/api/products/MLMDEMO01" | json_get "len(d['history'])")" = "61" ]
[ "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/products/NOPE")" = "404" ]

status() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
TRACK_BAD=(-X POST "$BASE/api/track" -H 'Content-Type: application/json' -d '{"url":"https://www.google.com/search"}')

if [ "$(curl -sf "$BASE/api/me" | json_get "d['read_only']")" = "True" ]; then
  echo "Modo solo lectura: se verifican los bloqueos"
  [ "$(status "${TRACK_BAD[@]}")" = "403" ]
  [ "$(status -X DELETE "$BASE/api/products/MLMDEMO02")" = "403" ]
  [ "$(status -X POST "$BASE/api/refresh-all")" = "403" ]
  [ "$(status "$BASE/api/meli/connect")" = "403" ]
  [ "$(curl -sf "$BASE/api/products" | json_get 'len(d)')" = "2" ]
else
  [ "$(status "${TRACK_BAD[@]}")" = "400" ]
  curl -sf -X DELETE "$BASE/api/products/MLMDEMO02" > /dev/null
  [ "$(curl -sf "$BASE/api/products" | json_get 'len(d)')" = "1" ]
fi

echo "Smoke test OK contra $BASE"

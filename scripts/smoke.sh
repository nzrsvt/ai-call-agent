#!/usr/bin/env bash
# Places a real call through Asterisk to the built-in test callee and checks the transcript.
# Needs a running stack (docker compose up) and API_KEY.
set -euo pipefail
url=${URL:-http://127.0.0.1:8000}
auth="X-API-Key: ${API_KEY:?}"

for _ in $(seq 30); do
    curl -sf "$url/health" >/dev/null && break
    sleep 1
done

# Asterisk may still be loading when the API is already up.
for _ in $(seq 15); do
    id=$(curl -sf "$url/calls" -H "$auth" -H 'Content-Type: application/json' \
        -d '{"number": "600", "purpose": "Smoke test"}' | sed -E 's/.*"id":"([^"]+)".*/\1/') && break
    sleep 2
done
echo "Call ${id:?the call was not accepted}"

for _ in $(seq 30); do
    call=$(curl -sf "$url/calls/$id" -H "$auth")
    [[ $call == *'"ended_at":null'* ]] || break
    sleep 1
done
echo "$call"
[[ $call == *'"status":"completed"'* && $call == *'We are open Monday to Saturday'* ]]
echo "OK: the agent greeted, listened and answered through Asterisk"

#!/usr/bin/env bash
# A few requests to the proxy. Usage: OWUI_API_KEY=sk-... PROXY_URL=http://localhost:8000 MODEL=my-model ./examples/curl.sh
set -euo pipefail
PROXY_URL=${PROXY_URL:-http://localhost:8000}
MODEL=${MODEL:-parity-test}
auth=(-H "Authorization: Bearer $OWUI_API_KEY" -H 'Content-Type: application/json')

echo '# One question: the answer comes back once tools and knowledge have run.'
curl -s "$PROXY_URL/v1/chat/completions" "${auth[@]}" -d "{
  \"model\": \"$MODEL\",
  \"messages\": [{\"role\": \"user\", \"content\": \"What is the secret code for the word orchid?\"}]
}" | tee /dev/stderr | python3 -c 'import json,sys; print(json.load(sys.stdin)["choices"][0]["message"]["content"])'

echo '# Streamed, with the tool calls as they happen, saved under a folder, then archived.'
curl -sN "$PROXY_URL/v1/chat/completions" "${auth[@]}" -d "{
  \"model\": \"$MODEL\",
  \"messages\": [{\"role\": \"user\", \"content\": \"What is the secret code for the word tulip?\"}],
  \"stream\": true, \"stream_options\": {\"include_usage\": true},
  \"include_output\": true, \"folder_path\": \"api/examples\", \"chat_retention\": \"archive\"
}"

echo '# Nothing kept: the chat is deleted once answered.'
curl -s "$PROXY_URL/v1/chat/completions" "${auth[@]}" -d "{
  \"model\": \"$MODEL\",
  \"messages\": [{\"role\": \"user\", \"content\": \"Say hello.\"}],
  \"chat_retention\": \"delete\"
}"
echo

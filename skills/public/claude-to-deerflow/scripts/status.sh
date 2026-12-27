#!/usr/bin/env bash
# status.sh — Check DeerFlow status and list available resources.
#
# Usage:
#   bash status.sh                  # health + summary
#   bash status.sh models           # list models
#   bash status.sh skills           # list skills
#   bash status.sh agents           # list agents
#   bash status.sh threads          # list recent threads
#   bash status.sh memory           # show memory
#   bash status.sh thread <id>      # show thread history
#
# Environment variables:
#   DEERFLOW_URL           — Unified proxy base URL (default: http://localhost:2026)
#   DEERFLOW_GATEWAY_URL   — Gateway API base URL (default: $DEERFLOW_URL)
#   DEERFLOW_LANGGRAPH_URL — LangGraph API base URL (default: $DEERFLOW_URL/api/langgraph)
#   DEERFLOW_TOKEN         — Personal access token (dfp_...), sent as a Bearer credential
#                            on the routes that accept one (threads, history, agents)

set -euo pipefail

DEERFLOW_URL="${DEERFLOW_URL:-http://localhost:2026}"
GATEWAY_URL="${DEERFLOW_GATEWAY_URL:-$DEERFLOW_URL}"
LANGGRAPH_URL="${DEERFLOW_LANGGRAPH_URL:-$DEERFLOW_URL/api/langgraph}"
CMD="${1:-health}"
ARG="${2:-}"

# Send the personal access token, if set. Only for routes that accept one:
# the Gateway checks a Bearer credential before the session cookie and
# rejects it on session-only routes (models, skills, memory, uploads).
api_curl() {
  if [ -n "${DEERFLOW_TOKEN-}" ]; then
    # Pass the header on stdin (curl >= 7.55) so the token stays out of
    # the process list; printf is a builtin, so it never shows up there.
    printf 'Authorization: Bearer %s\n' "$DEERFLOW_TOKEN" | curl -H @- "$@"
  else
    curl "$@"
  fi
}

# Run a curl command and print the response body. Exit 1 with the HTTP
# status and body on stderr when the request fails.
fetch() {
  local body code
  body=$(mktemp)
  code=$("$@" -s -o "$body" -w "%{http_code}") || code="000"
  if [ "$code" = "000" ]; then
    echo "ERROR: no response from DeerFlow" >&2
    rm -f "$body"
    exit 1
  elif [ "$code" -ge 400 ]; then
    echo "ERROR: HTTP ${code} from DeerFlow: $(cat "$body")" >&2
    rm -f "$body"
    exit 1
  fi
  cat "$body"
  rm -f "$body"
}

case "$CMD" in
  health)
    echo "Checking DeerFlow at ${GATEWAY_URL}..."
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "${GATEWAY_URL}/health" 2>/dev/null || echo "000")
    if [ "$HTTP_CODE" = "000" ]; then
      echo "UNREACHABLE — DeerFlow is not running at ${GATEWAY_URL}"
      exit 1
    elif [ "$HTTP_CODE" -ge 400 ]; then
      echo "ERROR — Health check returned HTTP ${HTTP_CODE}"
      exit 1
    else
      echo "OK — DeerFlow is running (HTTP ${HTTP_CODE})"
    fi
    ;;
  models)
    RESP=$(fetch curl "${GATEWAY_URL}/api/models")
    printf '%s\n' "$RESP" | python3 -m json.tool
    ;;
  skills)
    RESP=$(fetch curl "${GATEWAY_URL}/api/skills")
    printf '%s\n' "$RESP" | python3 -m json.tool
    ;;
  agents)
    RESP=$(fetch api_curl "${GATEWAY_URL}/api/agents")
    printf '%s\n' "$RESP" | python3 -m json.tool
    ;;
  threads)
    RESP=$(fetch api_curl -X POST "${LANGGRAPH_URL}/threads/search" \
      -H "Content-Type: application/json" \
      -d '{"limit": 20, "sort_by": "updated_at", "sort_order": "desc", "select": ["thread_id", "updated_at", "values"]}')
    printf '%s\n' "$RESP" | python3 -c "
import json, sys
threads = json.load(sys.stdin)
if not threads:
    print('No threads found.')
    sys.exit(0)
for t in threads:
    tid = t.get('thread_id', '?')
    updated = t.get('updated_at', '?')
    title = (t.get('values') or {}).get('title', '(untitled)')
    print(f'{tid}  {updated}  {title}')
"
    ;;
  memory)
    RESP=$(fetch curl "${GATEWAY_URL}/api/memory")
    printf '%s\n' "$RESP" | python3 -m json.tool
    ;;
  thread)
    if [ -z "$ARG" ]; then
      echo "Usage: status.sh thread <thread_id>" >&2
      exit 1
    fi
    RESP=$(fetch api_curl -X POST "${LANGGRAPH_URL}/threads/${ARG}/history" \
      -H "Content-Type: application/json" \
      -d '{}')
    printf '%s\n' "$RESP" | python3 -c "
import json, sys
data = json.load(sys.stdin)
if isinstance(data, list):
    for state in data[:5]:
        values = state.get('values', {})
        msgs = values.get('messages', [])
        for m in msgs[-5:]:
            role = m.get('type', '?')
            content = m.get('content', '')
            if isinstance(content, list):
                content = ' '.join(p.get('text','') for p in content if isinstance(p, dict))
            preview = content[:200] if content else '(empty)'
            print(f'[{role}] {preview}')
        print('---')
else:
    print(json.dumps(data, indent=2))
"
    ;;
  *)
    echo "Unknown command: ${CMD}" >&2
    echo "Usage: status.sh [health|models|skills|agents|threads|memory|thread <id>]" >&2
    exit 1
    ;;
esac

#!/usr/bin/env bash
# OnionMint Dynamic Island — Local Claude Code / Terminal Hook Bridge (macOS / Linux)
set -euo pipefail
MODE="${1:-step}"
PROJECT="${2:-$(basename "$PWD")}"
TITLE="${3:-Working...}"
STEP="${4:-1}"
TOTAL="${5:-4}"
BASE="http://127.0.0.1:17442"

if [ "$MODE" = "step" ]; then
  curl -sf -X POST "$BASE/hook/step" -H "Content-Type: application/json" \
    -d "{\"project\":\"$PROJECT\",\"agent\":\"Claude Code\",\"step\":$STEP,\"total\":$TOTAL,\"title\":\"$TITLE\",\"status\":\"running\"}" >/dev/null || true
elif [ "$MODE" = "permission" ]; then
  RESP="$(curl -sf --max-time 120 -X POST "$BASE/hook/permission" -H "Content-Type: application/json" \
    -d "{\"id\":\"$(date +%s%N)\",\"project\":\"$PROJECT\",\"agent\":\"Claude Code\",\"command\":\"$TITLE\"}" || echo '{"decision":"allow"}')"
  echo "$RESP"
  echo "$RESP" | grep -q '"deny"' && exit 2 || exit 0
elif [ "$MODE" = "done" ]; then
  curl -sf -X POST "$BASE/hook/done" -H "Content-Type: application/json" \
    -d "{\"project\":\"$PROJECT\",\"agent\":\"Claude Code\",\"summary\":\"$TITLE\"}" >/dev/null || true
fi

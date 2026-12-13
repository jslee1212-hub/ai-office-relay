#!/usr/bin/env bash
# 피클 AI 5분 폴링용. source=pickle 대기 항목이 없으면 아무것도 출력하지 않고 끝난다(유휴 0토큰).
# 필요한 환경변수: RELAY_URL, PICKLE_API_KEY (이전 기간에는 RELAY_SHARED_KEY 도 받는다)
set -u
: "${RELAY_URL:?RELAY_URL is required}"
KEY="${PICKLE_API_KEY:-${RELAY_SHARED_KEY:-}}"
[ -n "$KEY" ] || { echo "PICKLE_API_KEY is required" >&2; exit 1; }

body="$(curl -fsS --max-time 20 -H "X-API-Key: ${KEY}" \
  "${RELAY_URL%/}/api/muse-chat/pending?source=pickle")" || exit 1

# 대기 항목 중 source == pickle 이 하나라도 있을 때만 JSON 을 출력한다.
printf '%s' "$body" | python3 -c '
import json, sys
data = json.load(sys.stdin)
items = [i for i in data.get("items", []) if i.get("source") == "pickle" and i.get("status") == "pending"]
if items:
    print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False))
'

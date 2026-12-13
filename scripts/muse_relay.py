#!/usr/bin/env python3
"""릴레이 CLI 도우미. 주소와 키는 환경변수에서만 읽는다.

  export RELAY_URL=https://xxx.onrender.com
  export RELAY_API_KEY=...   # 처리기 자기 키(MUSE/PICKLE/GROKBOT_API_KEY 값). 예전 RELAY_SHARED_KEY 도 받는다
  python muse_relay.py fail <id> "<실패 이유>"
  python muse_relay.py signal [--source web,agent-room]
  python muse_relay.py pending [--source pickle]
  python muse_relay.py reply <id> "<답변>"
  python muse_relay.py feed
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _cfg() -> tuple[str, str]:
    url = os.environ.get("RELAY_URL", "").rstrip("/")
    key = os.environ.get("RELAY_API_KEY", "") or os.environ.get("RELAY_SHARED_KEY", "")
    if not url or not key:
        sys.exit("RELAY_URL 과 RELAY_API_KEY 환경변수가 필요합니다.")
    return url, key


def call(method: str, path: str, params: dict | None = None, body: dict | None = None):
    url, key = _cfg()
    if params:
        path += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url + path,
        data=data,
        method=method,
        headers={"X-API-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        sys.exit(f"HTTP {exc.code}: {exc.read().decode(errors='replace')}")
    except urllib.error.URLError as exc:
        sys.exit(f"연결 실패: {exc.reason}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("signal", "pending"):
        p = sub.add_parser(name)
        p.add_argument("--source", default="")
    p = sub.add_parser("reply")
    p.add_argument("id")
    p.add_argument("reply")
    p = sub.add_parser("fail")
    p.add_argument("id")
    p.add_argument("reason")
    sub.add_parser("feed")
    args = parser.parse_args(argv)

    if args.cmd == "signal":
        out = call("GET", "/api/muse-chat/signal", {"source": args.source})
    elif args.cmd == "pending":
        out = call("GET", "/api/muse-chat/pending", {"source": args.source})
    elif args.cmd == "reply":
        out = call("POST", "/api/muse-chat/reply", body={"id": args.id, "reply": args.reply})
    elif args.cmd == "fail":
        out = call("POST", "/api/muse-chat/fail", body={"id": args.id, "reason": args.reason})
    else:
        out = call("GET", "/api/agent-chat/feed")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

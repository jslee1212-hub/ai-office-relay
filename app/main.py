"""AI 비서실 릴레이 서버 (FastAPI).

웹 대시보드, 메타 뮤즈, 피클 AI 사이의 메시지를 중계한다.
모든 비밀값은 환경변수로만 읽고 코드에는 넣지 않는다.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

SOURCES = ("web", "agent-room", "pickle", "grokbot")
HISTORY_SOURCES = ("web", "pickle", "grokbot", "agent-room")
GIST_FILE = "ai_office_state.json"
WEBHOOK_TIMEOUT_SECONDS = 5
log = logging.getLogger("ai_office_relay")
MAX_ITEMS = 100
# 로그인 유지 30일 (2026-12-13). 환경변수 SESSION_TTL_SECONDS 가 있으면 그 값을 쓴다.
SESSION_TTL_DEFAULT_SECONDS = 30 * 24 * 60 * 60


def session_ttl_seconds() -> int:
    try:
        value = int(_env("SESSION_TTL_SECONDS", str(SESSION_TTL_DEFAULT_SECONDS)))
        return value if value > 0 else SESSION_TTL_DEFAULT_SECONDS
    except ValueError:
        return SESSION_TTL_DEFAULT_SECONDS


# ---------------------------------------------------------------- settings
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def state_file_path() -> str:
    return _env("STATE_FILE", "/tmp/ai_office_state.json")


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in _env("ALLOWED_EMAILS").split(",") if e.strip()}


def allowed_origins() -> list[str]:
    return [o.strip().rstrip("/") for o in _env("ALLOWED_ORIGINS").split(",") if o.strip()]


def rate_limit_per_min() -> int:
    try:
        return max(1, int(_env("RATE_LIMIT_PER_MIN", "60")))
    except ValueError:
        return 60


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------- sessions
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _session_secret() -> bytes:
    secret = _env("SESSION_SECRET")
    if secret:
        return secret.encode()
    shared = _env("RELAY_SHARED_KEY")
    if shared:
        return hashlib.sha256(b"ai-office-session:" + shared.encode()).digest()
    return b""


def issue_session_token(email: str, now: Optional[float] = None) -> tuple[str, int]:
    secret = _session_secret()
    if not secret:
        raise HTTPException(503, "session secret is not configured")
    exp = int((now if now is not None else time.time()) + session_ttl_seconds())
    body = _b64e(json.dumps({"email": email.lower(), "exp": exp}, separators=(",", ":")).encode())
    sig = _b64e(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}", exp


def verify_session_token(token: str, now: Optional[float] = None) -> Optional[str]:
    secret = _session_secret()
    if not secret or not token or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    expected = _b64e(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64d(body))
    except Exception:
        return None
    if int(data.get("exp", 0)) < (now if now is not None else time.time()):
        return None
    email = str(data.get("email", "")).lower()
    if email not in allowed_emails():
        return None
    return email


# ---------------------------------------------------------------- google
def verify_google_credential(credential: str) -> dict[str, Any]:
    """Google ID 토큰을 검증하고 claims(dict)를 돌려준다. 실패하면 예외.

    google-auth가 있으면 그것을, 없으면 tokeninfo 엔드포인트를 쓴다.
    pytest에서는 이 함수를 monkeypatch 한다.
    """
    client_id = _env("GOOGLE_CLIENT_ID")
    if not client_id:
        raise ValueError("GOOGLE_CLIENT_ID is not configured")
    try:
        from google.auth.transport import requests as g_requests
        from google.oauth2 import id_token

        return id_token.verify_oauth2_token(credential, g_requests.Request(), client_id)
    except ImportError:
        pass
    import urllib.parse
    import urllib.request

    url = "https://oauth2.googleapis.com/tokeninfo?" + urllib.parse.urlencode({"id_token": credential})
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310
        claims = json.loads(resp.read().decode())
    if claims.get("aud") != client_id:
        raise ValueError("audience mismatch")
    if claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise ValueError("bad issuer")
    return claims


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._snap_lock = threading.Lock()
        self._snap_latest: Optional[tuple[tuple[str, str], str]] = None
        self._snap_running = False

    # --- file io
    def load(self) -> list[dict[str, Any]]:
        path = state_file_path()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else []
        except FileNotFoundError:
            restored = self._restore_snapshot()
            if restored:
                self.save(restored)
            return restored
        except (json.JSONDecodeError, OSError):
            return []

    def save(self, items: list[dict[str, Any]]) -> None:
        items = self.prune(items)
        path = state_file_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        self._snapshot_async(items)

    @staticmethod
    def prune(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """최대 100개 유지. pending 과 acked 되지 않은 항목은 지우지 않는다."""
        if len(items) <= MAX_ITEMS:
            return items
        removable = [i for i in items if i["status"] == "done" and i.get("acked")]
        removable.sort(key=lambda i: i["created_at"])
        drop = set()
        for item in removable:
            if len(items) - len(drop) <= MAX_ITEMS:
                break
            drop.add(item["id"])
        return [i for i in items if i["id"] not in drop]

    # --- optional private gist backup
    @staticmethod
    def _gist_cfg() -> Optional[tuple[str, str]]:
        # GITHUB_GIST_ID / GITHUB_GIST_TOKEN 을 우선 쓰고, 예전 이름(SNAPSHOT_GIST_ID / GITHUB_TOKEN)도 받는다.
        gist = _env("GITHUB_GIST_ID") or _env("SNAPSHOT_GIST_ID")
        token = _env("GITHUB_GIST_TOKEN") or _env("GITHUB_TOKEN")
        return (gist, token) if gist and token else None

    def _snapshot_async(self, items: list[dict[str, Any]]) -> None:
        """muse-chat·agent-chat(자동 회의) 항목 전체를 비공개 Gist 에 올린다.

        여러 번 저장이 몰려도 순서가 뒤바뀌지 않도록 한 번에 하나만 올리고,
        올리는 동안 들어온 저장은 가장 최신 것 하나로 합쳐 이어서 올린다.
        """
        cfg = self._gist_cfg()
        if not cfg:
            return
        payload = json.dumps(items, ensure_ascii=False)
        with self._snap_lock:
            self._snap_latest = (cfg, payload)
            if self._snap_running:
                return
            self._snap_running = True
        run_background(self._snapshot_worker)

    def _snapshot_worker(self) -> None:
        while True:
            with self._snap_lock:
                job = self._snap_latest
                self._snap_latest = None
                if job is None:
                    self._snap_running = False
                    return
            self._snapshot(*job)

    @staticmethod
    def _snapshot(cfg: tuple[str, str], payload: str) -> None:
        import urllib.request

        gist, token = cfg
        body = json.dumps({"files": {GIST_FILE: {"content": payload}}}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/gists/{gist}",
            data=body,
            method="PATCH",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        try:
            urllib.request.urlopen(req, timeout=10).read()  # noqa: S310
        except Exception as exc:  # 백업 실패는 서비스에 영향을 주지 않는다
            log.warning("gist backup failed: %s", type(exc).__name__)

    def _restore_snapshot(self) -> list[dict[str, Any]]:
        cfg = self._gist_cfg()
        if not cfg:
            return []
        import urllib.request

        gist, token = cfg
        req = urllib.request.Request(
            f"https://api.github.com/gists/{gist}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        try:
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode())  # noqa: S310
            content = data["files"][GIST_FILE]["content"]
            items = json.loads(content)
            return items if isinstance(items, list) else []
        except Exception:
            return []


def run_background(fn: Any, *args: Any) -> None:
    """백그라운드 실행. pytest 에서는 monkeypatch 로 바로 실행하게 바꾼다."""
    threading.Thread(target=fn, args=args, daemon=True).start()


def gist_backup_enabled() -> bool:
    return Store._gist_cfg() is not None


def grokbot_webhook_enabled() -> bool:
    return bool(_env("GROKBOT_WEBHOOK_URL") and _env("GROKBOT_WEBHOOK_SECRET"))


def sign_webhook(secret: str, body: bytes, timestamp: Optional[str] = None) -> str:
    """Stripe 방식 서명 헤더 값: t=<unix>,v1=<hex hmac-sha256("t." + body)>."""
    t = timestamp or str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def post_grokbot_webhook(item: dict[str, Any]) -> bool:
    """그록봇 웹훅을 딱 한 번만 보낸다(C-1213-01: 재시도 없음). 실패하면 로그만 남긴다."""
    url, secret = _env("GROKBOT_WEBHOOK_URL"), _env("GROKBOT_WEBHOOK_SECRET")
    if not (url and secret):
        return False
    import urllib.request

    body = json.dumps(
        {"event": "grokbot_pending", "id": item["id"], "source": "grokbot", "created_at": item["created_at"]},
        separators=(",", ":"),
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-AI-Office-Signature": sign_webhook(secret, body)},
    )
    try:
        with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:  # noqa: S310
            resp.read()
        log.info("grokbot webhook sent for %s", item["id"])
        return True
    except Exception as exc:
        log.warning("grokbot webhook failed for %s (no retry): %s", item["id"], type(exc).__name__)
        return False


def new_item(message: str, source: str, **meeting: Any) -> dict[str, Any]:
    item = {
        "id": uuid.uuid4().hex,
        "message": message,
        "source": source,
        "status": "pending",
        "reply": None,
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "max_turns": None,
        "turns_left": None,
    }
    item.update(meeting)
    return item


def next_source(current: str) -> str:
    return "agent-room" if current == "pickle" else "pickle"


# ---------------------------------------------------------------- models
class GoogleAuthBody(BaseModel):
    credential: str = Field(min_length=1)


class SendBody(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    source: Literal["web", "agent-room", "pickle", "grokbot"] = "web"
    meeting_turns: int = Field(default=1, ge=1, le=10)
    # 어느 화면에서 보냈는지(directive=비서실 지시, chat=개별 대화). 없으면 예전과 같다.
    channel: Optional[Literal["directive", "chat"]] = None


class ReplyBody(BaseModel):
    id: str
    reply: str = Field(min_length=1, max_length=20000)


class AckBody(BaseModel):
    id: Optional[str] = None
    ids: Optional[list[str]] = None


# ---------------------------------------------------------------- app
def create_app() -> FastAPI:
    app = FastAPI(title="AI Office Relay", docs_url=None, redoc_url=None)
    store = Store()
    hits: dict[str, list[float]] = {}
    hits_lock = threading.Lock()

    # rate limit (CORS 보다 안쪽에 두어 429 응답에도 CORS 헤더가 붙는다)
    @app.middleware("http")
    async def rate_limit(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method == "OPTIONS" or not request.url.path.startswith("/api/"):
            return await call_next(request)
        key = request.client.host if request.client else "unknown"
        limit = rate_limit_per_min()
        now = time.time()
        with hits_lock:
            window = [t for t in hits.get(key, []) if now - t < 60]
            if len(window) >= limit:
                retry = max(1, int(60 - (now - window[0])) + 1)
                hits[key] = window
                return JSONResponse(
                    {"detail": "rate limit exceeded"}, status_code=429, headers={"Retry-After": str(retry)}
                )
            window.append(now)
            hits[key] = window
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins(),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
        max_age=600,
    )

    # --- auth dependencies
    def _key_ok(x_api_key: Optional[str]) -> bool:
        shared = _env("RELAY_SHARED_KEY")
        return bool(shared and x_api_key and hmac.compare_digest(x_api_key.encode(), shared.encode()))

    def require_key(x_api_key: Optional[str] = Header(default=None)) -> str:
        if not _key_ok(x_api_key):
            raise HTTPException(401, "invalid api key")
        return "api-key"

    def require_any(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> str:
        if _key_ok(x_api_key):
            return "api-key"
        if authorization and authorization.lower().startswith("bearer "):
            email = verify_session_token(authorization[7:].strip())
            if email:
                return email
        raise HTTPException(401, "unauthorized")

    def source_filter(source: Optional[str]) -> Optional[set[str]]:
        if not source:
            return None
        wanted = {s.strip() for s in source.split(",") if s.strip()}
        bad = wanted - set(SOURCES)
        if bad:
            raise HTTPException(422, f"unknown source: {','.join(sorted(bad))}")
        return wanted

    # --- routes
    @app.get("/health")
    def health(verbose: bool = False) -> dict[str, bool]:
        if not verbose:
            return {"ok": True}
        # 비밀값은 내보내지 않고 켜져 있는지만 알려 준다.
        return {"ok": True, "gist_backup": gist_backup_enabled(), "grokbot_webhook": grokbot_webhook_enabled()}

    @app.post("/api/auth/google")
    def auth_google(body: GoogleAuthBody) -> dict[str, Any]:
        try:
            claims = verify_google_credential(body.credential)
        except Exception:
            raise HTTPException(401, "invalid google credential")
        email = str(claims.get("email", "")).lower()
        verified = claims.get("email_verified", True)
        if verified in (False, "false", "False"):
            raise HTTPException(401, "email not verified")
        if not email or email not in allowed_emails():
            raise HTTPException(403, "email not allowed")
        token, exp = issue_session_token(email)
        return {"token": token, "email": email, "name": claims.get("name"), "expires_at": exp}

    @app.post("/api/muse-chat")
    @app.post("/api/muse-chat/send")
    def send(body: SendBody, _: str = Depends(require_any)) -> dict[str, Any]:
        with store.lock:
            items = store.load()
            if body.meeting_turns >= 2:
                item = new_item(
                    body.message,
                    "agent-room",
                    meeting_id=uuid.uuid4().hex,
                    topic=body.message,
                    turn_index=1,
                    max_turns=body.meeting_turns,
                    turns_left=body.meeting_turns - 1,
                )
            else:
                item = new_item(body.message, body.source)
            if body.channel:
                item["channel"] = body.channel
            items.append(item)
            store.save(items)
        if item["source"] == "grokbot" and grokbot_webhook_enabled():
            run_background(post_grokbot_webhook, dict(item))
        return {"ok": True, "item": item}

    @app.get("/api/muse-chat/signal")
    def signal(source: Optional[str] = None, _: str = Depends(require_key)) -> dict[str, Any]:
        wanted = source_filter(source)
        with store.lock:
            pending = [i for i in store.load() if i["status"] == "pending" and (not wanted or i["source"] in wanted)]
        return {
            "has_pending": bool(pending),
            "pending_count": len(pending),
            "pending_sources": sorted({i["source"] for i in pending}),
        }

    @app.get("/api/muse-chat/pending")
    def pending(source: Optional[str] = None, _: str = Depends(require_key)) -> dict[str, Any]:
        wanted = source_filter(source)
        with store.lock:
            items = [i for i in store.load() if i["status"] == "pending" and (not wanted or i["source"] in wanted)]
        items.sort(key=lambda i: i["created_at"])
        return {"count": len(items), "items": items}

    @app.post("/api/muse-chat/reply")
    def reply(body: ReplyBody, _: str = Depends(require_key)) -> dict[str, Any]:
        with store.lock:
            items = store.load()
            item = next((i for i in items if i["id"] == body.id), None)
            if item is None:
                raise HTTPException(404, "item not found")
            if item["status"] == "done":
                # 방어 2: 같은 id 에 두 번 답해도 다음 턴을 만들지 않는다.
                return {"ok": True, "duplicate": True, "item": item, "next": None}
            item["status"] = "done"
            item["reply"] = body.reply
            item["replied_at"] = now_iso()
            nxt = None
            turns_left = item.get("turns_left") or 0
            meeting_id = item.get("meeting_id")
            if meeting_id and turns_left > 0:
                # 방어 3: 같은 회의에 pending 턴이 이미 있으면 새 턴을 만들지 않는다.
                has_pending = any(
                    i["meeting_id"] == meeting_id and i["status"] == "pending" for i in items if i["id"] != item["id"]
                )
                if not has_pending:
                    next_turn = int(item["turn_index"]) + 1
                    nxt = new_item(
                        f"[자동 회의 {next_turn}/{item['max_turns']}] {item['topic']}\n\n직전 의견:\n{body.reply}",
                        next_source(item["source"]),
                        meeting_id=meeting_id,
                        topic=item["topic"],
                        turn_index=next_turn,
                        max_turns=item["max_turns"],
                        turns_left=turns_left - 1,
                    )
                    items.append(nxt)
            store.save(items)
        return {"ok": True, "duplicate": False, "item": item, "next": nxt}

    @app.get("/api/muse-chat/replies")
    def replies(
        source: Optional[str] = None,
        include_acked: bool = False,
        limit: int = Query(default=20, ge=1, le=100),
        _: str = Depends(require_any),
    ) -> dict[str, Any]:
        wanted = source_filter(source)
        with store.lock:
            items = [
                i
                for i in store.load()
                if i["status"] == "done" and (include_acked or not i["acked"]) and (not wanted or i["source"] in wanted)
            ]
        items.sort(key=lambda i: i["replied_at"] or "")
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    @app.post("/api/muse-chat/ack")
    def ack(body: AckBody, _: str = Depends(require_any)) -> dict[str, Any]:
        ids = set(body.ids or [])
        if body.id:
            ids.add(body.id)
        if not ids:
            raise HTTPException(422, "id or ids required")
        acked = 0
        with store.lock:
            items = store.load()
            for item in items:
                if item["id"] in ids and not item["acked"]:
                    item["acked"] = True
                    acked += 1
            store.save(items)
        return {"ok": True, "acked": acked}

    @app.get("/api/chat/history")
    def chat_history(
        source: str = Query(...),
        limit: int = Query(default=50, ge=1, le=100),
        _: str = Depends(require_any),
    ) -> dict[str, Any]:
        """개별 대화 탭용: 한 AI 와의 1:1 대화를 ack 여부와 상관없이 시간순으로 돌려준다."""
        if source not in HISTORY_SOURCES:
            raise HTTPException(422, f"unknown source: {source}")
        with store.lock:
            items = [i for i in store.load() if i["source"] == source and not i.get("meeting_id")]
        items.sort(key=lambda i: i["created_at"])
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    @app.get("/api/agent-chat/feed")
    def feed(limit: int = Query(default=100, ge=1, le=100), _: str = Depends(require_any)) -> dict[str, Any]:
        with store.lock:
            items = sorted(store.load(), key=lambda i: i["created_at"])
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    return app


app = create_app()

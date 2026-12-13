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
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

SOURCES = ("web", "agent-room", "pickle", "grokbot", "claude")
HISTORY_SOURCES = ("web", "pickle", "grokbot", "agent-room", "claude")
# 재성님 로그인으로만 일을 넣을 수 있는 대상(데이터·도구 권한이 큰 AI). 처리기 키로는 못 보낸다.
SESSION_ONLY_TARGETS = ("grokbot", "claude")
CLAUDE_TRIGGER_TIMEOUT_SECONDS = 10
GIST_FILE = "ai_office_state.json"
WEBHOOK_TIMEOUT_SECONDS = 5
log = logging.getLogger("ai_office_relay")
MAX_ITEMS = 100
# [검토 수정 2026-12-13] 처리기별 키: 키마다 다룰 수 있는 source 를 묶는다.
KEY_SCOPES = {
    "muse": ("MUSE_API_KEY", ("web", "agent-room")),
    "pickle": ("PICKLE_API_KEY", ("pickle",)),
    "grokbot": ("GROKBOT_API_KEY", ("grokbot",)),
    "claude": ("CLAUDE_API_KEY", ("claude",)),
}
# 예전 공용 키(RELAY_SHARED_KEY)는 이전 기간에만 쓴다. 그록봇 항목은 다룰 수 없다.
LEGACY_KEY_SOURCES = ("web", "agent-room", "pickle")
REWAKE_MIN_SECONDS = 600  # 사람이 누르는 '다시 깨우기'는 항목당 10분에 한 번
SHRINK_GUARD_MIN = 10  # 백업 항목이 이 수 이상일 때, 절반 아래로 줄어든 저장은 Gist 에 올리지 않는다
# [2026-12-13] 파일 첨부: 파일당 5MB, 메시지당 5개. 본문은 디스크(DATA_DIR/attachments)에만 두고,
# 상태·Gist 백업에는 메타데이터와 짧은 텍스트 미리보기만 넣는다.
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 5
TEXT_PREVIEW_CHARS = 1000
INLINE_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
TEXT_EXTENSIONS = (
    ".txt", ".md", ".csv", ".tsv", ".json", ".log", ".py", ".js", ".ts", ".html", ".css", ".xml",
    ".yaml", ".yml", ".ini", ".toml", ".sh", ".sql",
)
ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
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


def retention_days() -> int:
    try:
        return max(1, int(_env("RETENTION_DAYS", "14")))
    except ValueError:
        return 14


def trust_proxy_headers() -> bool:
    return _env("TRUST_PROXY_HEADERS").strip().lower() in ("1", "true", "yes")


def data_dir() -> str:
    return _env("DATA_DIR") or os.path.dirname(state_file_path()) or "."


def attachments_dir() -> str:
    return os.path.join(data_dir(), "attachments")


def public_base_url() -> str:
    """웹훅에 넣을 릴레이 주소. Render 는 RENDER_EXTERNAL_URL 을 자동으로 넣어 준다."""
    return (_env("PUBLIC_BASE_URL") or _env("RENDER_EXTERNAL_URL")).rstrip("/")


def sanitize_filename(name: str) -> str:
    """경로·제어문자를 빼고 안전한 파일 이름만 남긴다(경로 순회 방지). 디스크에는 이 이름을 쓰지 않는다."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    name = name.strip().strip(".").strip()
    if not name:
        name = "file"
    if len(name) > 120:
        base, dot, ext = name.rpartition(".")
        name = (base[: 120 - len(ext) - 1] + "." + ext) if dot and len(ext) <= 10 else name[:120]
    return name


def sanitize_content_type(value: Optional[str], name: str) -> str:
    ct = (value or "").split(";")[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*", ct or "-"):
        import mimetypes

        ct = (mimetypes.guess_type(name)[0] or "application/octet-stream").lower()
    return ct


def is_text_like(content_type: str, name: str) -> bool:
    return (
        content_type.startswith("text/")
        or content_type in ("application/json", "application/xml", "application/x-yaml", "application/csv")
        or name.lower().endswith(TEXT_EXTENSIONS)
    )


def make_text_preview(data: bytes, content_type: str, name: str) -> Optional[str]:
    if not is_text_like(content_type, name) or b"\x00" in data[:4096]:
        return None
    text = data[: TEXT_PREVIEW_CHARS * 4].decode("utf-8", errors="replace")
    text = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
    return text[:TEXT_PREVIEW_CHARS]


def attachment_paths(att_id: str) -> tuple[str, str]:
    if not ATTACHMENT_ID_RE.match(att_id or ""):
        raise ValueError("bad attachment id")
    base = os.path.join(attachments_dir(), att_id)
    return base, base + ".json"


def save_attachment(data: bytes, name: str, content_type: Optional[str], uploaded_by: str) -> dict[str, Any]:
    clean = sanitize_filename(name)
    ct = sanitize_content_type(content_type, clean)
    att_id = uuid.uuid4().hex
    meta = {
        "id": att_id,
        "name": clean,
        "content_type": ct,
        "size": len(data),
        "is_image": ct in INLINE_IMAGE_TYPES,
        "text_preview": make_text_preview(data, ct, clean),
        "created_at": now_iso(),
        "uploaded_by": uploaded_by,
    }
    os.makedirs(attachments_dir(), exist_ok=True)
    blob_path, meta_path = attachment_paths(att_id)
    for path, payload in ((blob_path, data), (meta_path, json.dumps(meta, ensure_ascii=False).encode("utf-8"))):
        tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    return meta


def load_attachment_meta(att_id: str) -> Optional[dict[str, Any]]:
    try:
        _, meta_path = attachment_paths(att_id)
        with open(meta_path, encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError):
        return None


def public_attachment(meta: dict[str, Any]) -> dict[str, Any]:
    """메시지·백업에 넣는 메타데이터(올린 쪽 정보는 빼고 다운로드 경로를 붙인다)."""
    return {
        "id": meta["id"],
        "name": meta["name"],
        "content_type": meta["content_type"],
        "size": meta["size"],
        "is_image": bool(meta.get("is_image")),
        "text_preview": meta.get("text_preview"),
        "created_at": meta.get("created_at"),
        "download_path": f"/api/attachments/{meta['id']}",
    }


def attachments_for_ai(item: dict[str, Any]) -> list[dict[str, Any]]:
    """AI 에게 넘길 첨부 목록(파일명, 타입, 크기, 다운로드 경로/URL, 텍스트면 미리보기)."""
    base = public_base_url()
    out = []
    for att in item.get("attachments") or []:
        entry = {
            "id": att["id"],
            "name": att["name"],
            "content_type": att["content_type"],
            "size": att["size"],
            "is_image": att.get("is_image", False),
            "download_path": att["download_path"],
        }
        if base:
            entry["url"] = base + att["download_path"]
        if att.get("text_preview"):
            entry["text_preview"] = att["text_preview"]
        out.append(entry)
    return out


def describe_attachments(item: dict[str, Any]) -> str:
    lines = []
    for att in attachments_for_ai(item):
        line = f"- {att['name']} ({att['content_type']}, {att['size']} bytes) {att.get('url') or att['download_path']}"
        if att.get("text_preview"):
            line += "\n  미리보기: " + att["text_preview"][:500].replace("\n", "\n  ")
        lines.append(line)
    return "\n".join(lines)


class StateUnavailable(Exception):
    """상태를 믿을 수 없을 때(파일 손상, 복원 실패). 빈 목록으로 덮어쓰지 않으려고 요청을 503 으로 막는다."""


class Principal:
    """요청한 쪽. kind 는 session(재성님 로그인) 또는 key(처리기)."""

    def __init__(self, kind: str, name: str, sources: tuple[str, ...]) -> None:
        self.kind = kind
        self.name = name
        self.sources = frozenset(sources)

    @property
    def is_session(self) -> bool:
        return self.kind == "session"


def key_principal(x_api_key: Optional[str]) -> Optional[Principal]:
    """X-API-Key 값으로 처리기를 찾는다. 모르는 키면 None."""
    if not x_api_key:
        return None
    given = x_api_key.encode()
    found: Optional[Principal] = None
    for name, (env_name, sources) in KEY_SCOPES.items():
        value = _env(env_name)
        if value and hmac.compare_digest(given, value.encode()) and found is None:
            found = Principal("key", name, sources)
    legacy = _env("RELAY_SHARED_KEY")
    if found is None and legacy and hmac.compare_digest(given, legacy.encode()):
        found = Principal("key", "legacy", LEGACY_KEY_SOURCES)
    return found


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
        self._last_snapshot_count: Optional[int] = None
        self.backup_blocked = False

    # --- file io
    def load(self) -> list[dict[str, Any]]:
        """상태를 읽는다. 믿을 수 없는 상태면 빈 목록 대신 StateUnavailable 을 던진다(백업 덮어쓰기 방지)."""
        path = state_file_path()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, list):
                raise ValueError("state is not a list")
            if self._last_snapshot_count is None:
                self._last_snapshot_count = len(data)
            return data
        except FileNotFoundError:
            if not self._gist_cfg():
                return []
            restored = self._restore_snapshot()
            if restored is None:
                log.error("state file missing and gist restore failed; refusing writes")
                raise StateUnavailable("state restore failed")
            self._last_snapshot_count = len(restored)
            self._write_file(restored)
            return restored
        except (ValueError, OSError) as exc:  # JSONDecodeError 는 ValueError
            log.error("state file unreadable: %s", type(exc).__name__)
            self._quarantine(path)
            if self._gist_cfg():
                restored = self._restore_snapshot()
                if restored is not None:
                    self._last_snapshot_count = len(restored)
                    self._write_file(restored)
                    return restored
            raise StateUnavailable("state file unreadable")

    @staticmethod
    def _quarantine(path: str) -> None:
        """깨진 파일은 지우지 않고 옆으로 옮겨 둔다(원인 확인용)."""
        try:
            os.replace(path, f"{path}.corrupt.{int(time.time())}")
        except OSError:
            pass

    def _write_file(self, items: list[dict[str, Any]]) -> None:
        path = state_file_path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def save(self, items: list[dict[str, Any]]) -> None:
        items = self.prune(items)
        self._write_file(items)
        self._snapshot_async(items)

    @staticmethod
    def prune(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """최대 100개 유지. pending 은 지우지 않는다.

        [검토 수정] 자동 회의 탭 항목(meeting, agent-room)은 화면에서 ack 되지 않으므로 완료되면 정리 대상에 넣고,
        ack 안 된 완료 항목도 RETENTION_DAYS(기본 14일)가 지나면 정리 대상에 넣는다.
        """
        if len(items) <= MAX_ITEMS:
            return items
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days())).isoformat(timespec="milliseconds")

        def can_drop(i: dict[str, Any]) -> bool:
            if i["status"] != "done":
                return False
            if i.get("acked") or i.get("meeting_id") or i.get("source") == "agent-room":
                return True
            return (i.get("replied_at") or i["created_at"]) < cutoff

        removable = [i for i in items if can_drop(i)]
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
        count = len(items)
        last = self._last_snapshot_count
        if last is not None and last >= SHRINK_GUARD_MIN and count < last / 2:
            # [검토 수정] 갑자기 절반 아래로 줄어든 상태는 사고일 가능성이 커서 백업을 덮어쓰지 않는다.
            self.backup_blocked = True
            log.error("gist backup skipped: item count dropped %s -> %s", last, count)
            return
        self.backup_blocked = False
        self._last_snapshot_count = count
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

    def _restore_snapshot(self) -> Optional[list[dict[str, Any]]]:
        """Gist 에서 읽는다. 실패하면 None(빈 목록과 구별한다)."""
        cfg = self._gist_cfg()
        if not cfg:
            return None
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
            return items if isinstance(items, list) else None
        except Exception as exc:
            log.error("gist restore failed: %s", type(exc).__name__)
            return None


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

    payload: dict[str, Any] = {
        "event": "grokbot_pending",
        "id": item["id"],
        "source": "grokbot",
        "created_at": item["created_at"],
    }
    if item.get("attachments"):
        payload["attachments"] = attachments_for_ai(item)
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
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


def claude_trigger_enabled() -> bool:
    return bool(_env("CLAUDE_TRIGGER_URL") and _env("CLAUDE_TRIGGER_TOKEN"))


def post_claude_trigger(item: dict[str, Any]) -> bool:
    """클로드 루틴을 딱 한 번 깨운다(C-1213-01: 재시도 없음). 실패하면 로그만 남긴다.

    CLAUDE_TRIGGER_URL: 루틴 실행(fire) 주소, CLAUDE_TRIGGER_TOKEN: 그 루틴의 API 토큰.
    CLAUDE_TRIGGER_EXTRA_HEADERS: 필요하면 JSON 객체로 추가 헤더(예: API 버전 헤더). 그록봇이 쓰는 호출과 맞춘다.
    본문 text 에는 재성님이 쓴 글과 항목 id 만 넣는다(재성님 로그인으로만 만들 수 있는 항목).
    """
    url, token = _env("CLAUDE_TRIGGER_URL"), _env("CLAUDE_TRIGGER_TOKEN")
    if not (url and token):
        return False
    import urllib.request

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    try:
        extra = json.loads(_env("CLAUDE_TRIGGER_EXTRA_HEADERS") or "{}")
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
    except ValueError:
        log.warning("CLAUDE_TRIGGER_EXTRA_HEADERS is not valid JSON; ignored")
    text = (
        "[AI 비서실] 재성님이 대시보드 '개별 대화 > 클로드'에 쓴 글입니다.\n"
        f"item_id: {item['id']}\n"
        "답은 릴레이 POST /api/muse-chat/reply {id, reply} 로 올려 주세요.\n\n"
        f"{item['message']}"
    )
    if item.get("attachments"):
        text += (
            "\n\n[첨부 파일] (받으려면 X-API-Key 헤더로 GET)\n" + describe_attachments(item)
        )
    body_payload: dict[str, Any] = {"text": text}
    body = json.dumps(body_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=CLAUDE_TRIGGER_TIMEOUT_SECONDS) as resp:  # noqa: S310
            resp.read()
        log.info("claude trigger fired for %s", item["id"])
        return True
    except Exception as exc:
        log.warning("claude trigger failed for %s (no retry): %s", item["id"], type(exc).__name__)
        return False


WAKERS = {"grokbot": (grokbot_webhook_enabled, "post_grokbot_webhook"), "claude": (claude_trigger_enabled, "post_claude_trigger")}


def wake(item: dict[str, Any]) -> bool:
    """항목 source 에 맞는 깨우기를 한 번 보낸다(테스트에서 바꿔 끼울 수 있게 이름으로 찾는다)."""
    enabled, fn_name = WAKERS[item["source"]]
    return bool(enabled() and globals()[fn_name](item))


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
    # 첨부가 있으면 글이 비어도 된다(검증은 send 에서).
    message: str = Field(default="", max_length=8000)
    source: Literal["web", "agent-room", "pickle", "grokbot", "claude"] = "web"
    meeting_turns: int = Field(default=1, ge=1, le=10)
    # 어느 화면에서 보냈는지(directive=비서실 지시, chat=개별 대화). 없으면 예전과 같다.
    channel: Optional[Literal["directive", "chat"]] = None
    attachment_ids: Optional[list[str]] = Field(default=None, max_length=MAX_ATTACHMENTS_PER_MESSAGE)


class ReplyBody(BaseModel):
    id: str
    reply: str = Field(min_length=1, max_length=20000)


class AckBody(BaseModel):
    id: Optional[str] = None
    ids: Optional[list[str]] = None


class FailBody(BaseModel):
    id: str
    reason: str = Field(min_length=1, max_length=500)


class RewakeBody(BaseModel):
    id: str


# ---------------------------------------------------------------- app
def create_app() -> FastAPI:
    app = FastAPI(title="AI Office Relay", docs_url=None, redoc_url=None)
    store = Store()
    hits: dict[str, list[float]] = {}
    hits_lock = threading.Lock()

    @app.exception_handler(StateUnavailable)
    async def state_unavailable(_request: Request, _exc: StateUnavailable):  # type: ignore[no-untyped-def]
        return JSONResponse({"detail": "state unavailable (restore failed); writes are blocked"}, status_code=503)

    def rate_key(request: Request) -> str:
        """[검토 수정] 처리기는 키별로, 사람은 실제 접속 IP 별로 센다(Render 프록시 IP 하나로 묶이지 않게)."""
        principal = key_principal(request.headers.get("x-api-key"))
        if principal is not None:
            return "key:" + principal.name
        if trust_proxy_headers():
            forwarded = request.headers.get("x-forwarded-for", "")
            first = forwarded.split(",")[0].strip()
            if first:
                return "ip:" + first
        return "ip:" + (request.client.host if request.client else "unknown")

    # rate limit (CORS 보다 안쪽에 두어 429 응답에도 CORS 헤더가 붙는다)
    @app.middleware("http")
    async def rate_limit(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method == "OPTIONS" or not request.url.path.startswith("/api/"):
            return await call_next(request)
        key = rate_key(request)
        limit = rate_limit_per_min()
        now = time.time()
        with hits_lock:
            if len(hits) > 1000:
                for old_key in [k for k, v in hits.items() if not v or now - v[-1] >= 60]:
                    hits.pop(old_key, None)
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
        expose_headers=["Content-Disposition"],
        max_age=600,
    )

    # --- auth dependencies
    def _session_principal(authorization: Optional[str]) -> Optional[Principal]:
        if authorization and authorization.lower().startswith("bearer "):
            email = verify_session_token(authorization[7:].strip())
            if email:
                return Principal("session", email, SOURCES)
        return None

    def require_key(x_api_key: Optional[str] = Header(default=None)) -> Principal:
        principal = key_principal(x_api_key)
        if principal is None:
            raise HTTPException(401, "invalid api key")
        return principal

    def require_any(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> Principal:
        principal = key_principal(x_api_key) or _session_principal(authorization)
        if principal is None:
            raise HTTPException(401, "unauthorized")
        return principal

    def require_session(authorization: Optional[str] = Header(default=None)) -> Principal:
        principal = _session_principal(authorization)
        if principal is None:
            raise HTTPException(401, "login required")
        return principal

    def source_filter(source: Optional[str]) -> Optional[set[str]]:
        if not source:
            return None
        wanted = {s.strip() for s in source.split(",") if s.strip()}
        bad = wanted - set(SOURCES)
        if bad:
            raise HTTPException(422, f"unknown source: {','.join(sorted(bad))}")
        return wanted

    def scoped(principal: Principal, source: Optional[str]) -> set[str]:
        """요청한 source 를 키 권한 안으로 좁힌다. 권한 밖을 콕 집어 요청하면 403."""
        wanted = source_filter(source)
        if wanted is None:
            return set(principal.sources)
        if not principal.is_session and wanted - principal.sources:
            raise HTTPException(403, "source not allowed for this key")
        return wanted & principal.sources

    def check_item_scope(principal: Principal, item: dict[str, Any]) -> None:
        if item["source"] not in principal.sources:
            raise HTTPException(403, "item not allowed for this key")

    # --- routes
    @app.get("/health")
    def health(verbose: bool = False) -> dict[str, bool]:
        if not verbose:
            return {"ok": True}
        # 비밀값은 내보내지 않고 켜져 있는지만 알려 준다.
        return {
            "ok": True,
            "gist_backup": gist_backup_enabled(),
            "gist_backup_blocked": store.backup_blocked,
            "grokbot_webhook": grokbot_webhook_enabled(),
            "claude_trigger": claude_trigger_enabled(),
        }

    @app.post("/api/auth/google")
    def auth_google(body: GoogleAuthBody) -> dict[str, Any]:
        try:
            claims = verify_google_credential(body.credential)
        except Exception:
            raise HTTPException(401, "invalid google credential")
        email = str(claims.get("email", "")).lower()
        verified = claims.get("email_verified", False)
        if verified not in (True, "true", "True"):
            raise HTTPException(401, "email not verified")
        if not email or email not in allowed_emails():
            raise HTTPException(403, "email not allowed")
        token, exp = issue_session_token(email)
        return {"token": token, "email": email, "name": claims.get("name"), "expires_at": exp}

    @app.post("/api/muse-chat")
    @app.post("/api/muse-chat/send")
    def send(body: SendBody, principal: Principal = Depends(require_any)) -> dict[str, Any]:
        target = "agent-room" if body.meeting_turns >= 2 else body.source
        if not principal.is_session and (target in SESSION_ONLY_TARGETS or target not in principal.sources):
            # [검토 수정] 처리기 키로는 그록봇·클로드에게 일을 넣을 수 없고, 자기 차례 source 로만 보낼 수 있다.
            raise HTTPException(403, "this key cannot send to that source")
        attachments: list[dict[str, Any]] = []
        for att_id in dict.fromkeys(body.attachment_ids or []):
            meta = load_attachment_meta(att_id)
            if meta is None:
                raise HTTPException(404, f"attachment not found: {att_id[:40]}")
            attachments.append(public_attachment(meta))
        if not body.message.strip() and not attachments:
            raise HTTPException(400, "message or attachment required")
        with store.lock:
            items = store.load()
            if body.meeting_turns >= 2:
                item = new_item(
                    body.message,
                    "agent-room",
                    meeting_id=uuid.uuid4().hex,
                    topic=body.message.strip() or "(첨부 파일)",
                    turn_index=1,
                    max_turns=body.meeting_turns,
                    turns_left=body.meeting_turns - 1,
                )
            else:
                item = new_item(body.message, body.source)
            if body.channel:
                item["channel"] = body.channel
            if attachments:
                item["attachments"] = attachments
            if item["source"] in WAKERS:
                item["last_wake_at"] = item["created_at"]
                item["wake_count"] = 1
            items.append(item)
            store.save(items)
        if item["source"] in WAKERS and WAKERS[item["source"]][0]():
            run_background(wake, dict(item))
        return {"ok": True, "item": item}

    @app.post("/api/attachments")
    async def upload_attachment(request: Request, principal: Principal = Depends(require_any)) -> dict[str, Any]:
        """파일 1개 올리기. multipart/form-data(file) 또는 JSON {name, content_type, data_base64}."""
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_ATTACHMENT_BYTES * 4 // 3 + 64 * 1024:
            raise HTTPException(413, "file too large (max 5MB)")
        ctype = (request.headers.get("content-type") or "").lower()
        if ctype.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise HTTPException(400, "file field required")
            chunks, total = [], 0
            while True:
                chunk = await upload.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    await upload.close()
                    raise HTTPException(413, "file too large (max 5MB)")
                chunks.append(chunk)
            await upload.close()
            data, name, content_type = b"".join(chunks), upload.filename or "file", upload.content_type
        elif ctype.startswith("application/json"):
            try:
                payload = await request.json()
                encoded = str(payload.get("data_base64") or "")
                if "," in encoded[:100] and encoded.startswith("data:"):
                    encoded = encoded.split(",", 1)[1]
                if len(encoded) > MAX_ATTACHMENT_BYTES * 4 // 3 + 8:
                    raise HTTPException(413, "file too large (max 5MB)")
                data = base64.b64decode(encoded, validate=True)
                name, content_type = str(payload.get("name") or "file"), payload.get("content_type")
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(400, "invalid JSON body (name, content_type, data_base64)")
        else:
            raise HTTPException(415, "use multipart/form-data or application/json")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, "file too large (max 5MB)")
        if not data:
            raise HTTPException(400, "empty file")
        meta = save_attachment(data, name, content_type, principal.kind + ":" + principal.name)
        return {"ok": True, "attachment": public_attachment(meta)}

    @app.get("/api/attachments/{att_id}")
    def download_attachment(att_id: str, _: Principal = Depends(require_any)) -> Any:
        meta = load_attachment_meta(att_id)
        blob_path = None
        if meta is not None:
            blob_path, _meta_path = attachment_paths(att_id)
            if not os.path.exists(blob_path):
                blob_path = None
        if meta is None or blob_path is None:
            # Render 재시작으로 디스크가 비면 여기로 온다(메타데이터는 메시지에 남아 있어도 본문은 없다).
            return JSONResponse({"detail": "attachment not found (file may have expired)"}, status_code=404)
        import urllib.parse

        inline = bool(meta.get("is_image")) and meta.get("content_type") in INLINE_IMAGE_TYPES
        quoted = urllib.parse.quote(meta["name"], safe="")
        ascii_name = "".join(ch if ch.isascii() and ch not in '"\\' else "_" for ch in meta["name"]) or "file"
        disposition = f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"
        media_type = meta["content_type"] if inline else (meta["content_type"] or "application/octet-stream")
        return FileResponse(
            blob_path,
            media_type=media_type,
            headers={
                "Content-Disposition": disposition,
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox",
                "Cache-Control": "private, max-age=3600",
            },
        )

    @app.get("/api/muse-chat/signal")
    def signal(source: Optional[str] = None, principal: Principal = Depends(require_key)) -> dict[str, Any]:
        wanted = scoped(principal, source)
        with store.lock:
            pending = [i for i in store.load() if i["status"] == "pending" and i["source"] in wanted]
        return {
            "has_pending": bool(pending),
            "pending_count": len(pending),
            "pending_sources": sorted({i["source"] for i in pending}),
        }

    @app.get("/api/muse-chat/pending")
    def pending(source: Optional[str] = None, principal: Principal = Depends(require_key)) -> dict[str, Any]:
        wanted = scoped(principal, source)
        with store.lock:
            items = [i for i in store.load() if i["status"] == "pending" and i["source"] in wanted]
        items.sort(key=lambda i: i["created_at"])
        return {"count": len(items), "items": items}

    @app.post("/api/muse-chat/reply")
    def reply(body: ReplyBody, principal: Principal = Depends(require_key)) -> dict[str, Any]:
        with store.lock:
            items = store.load()
            item = next((i for i in items if i["id"] == body.id), None)
            if item is None:
                raise HTTPException(404, "item not found")
            check_item_scope(principal, item)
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
                    if item.get("attachments"):
                        nxt["attachments"] = item["attachments"]
                    items.append(nxt)
            store.save(items)
        return {"ok": True, "duplicate": False, "item": item, "next": nxt}

    @app.post("/api/muse-chat/fail")
    def fail(body: FailBody, principal: Principal = Depends(require_key)) -> dict[str, Any]:
        """[검토 수정] 처리기가 답을 못 만들 때 항목을 '처리 실패'로 닫는다. 회의는 다음 턴으로 넘어가지 않는다."""
        with store.lock:
            items = store.load()
            item = next((i for i in items if i["id"] == body.id), None)
            if item is None:
                raise HTTPException(404, "item not found")
            check_item_scope(principal, item)
            if item["status"] == "done":
                return {"ok": True, "duplicate": True, "item": item}
            item["status"] = "done"
            item["failed"] = True
            item["reply"] = "[처리 실패] " + body.reason
            item["replied_at"] = now_iso()
            store.save(items)
        return {"ok": True, "duplicate": False, "item": item}

    @app.post("/api/muse-chat/rewake")
    def rewake(body: RewakeBody, _: Principal = Depends(require_session)) -> dict[str, Any]:
        """[검토 수정] 재성님이 화면에서 직접 누르는 '다시 깨우기'. 그록봇·클로드 항목만, 항목당 10분에 한 번.

        자동 재시도가 아니라 사람이 정하는 재발송이라 C-1213-01 과 맞는다.
        """
        with store.lock:
            items = store.load()
            item = next((i for i in items if i["id"] == body.id), None)
            if item is None:
                raise HTTPException(404, "item not found")
            if item["status"] != "pending":
                raise HTTPException(409, "item is not pending")
            if item["source"] not in WAKERS:
                raise HTTPException(422, "only grokbot/claude items can be re-woken (others poll)")
            if not WAKERS[item["source"]][0]():
                raise HTTPException(503, "wake is not configured for this source")
            last = item.get("last_wake_at") or item["created_at"]
            try:
                elapsed = time.time() - datetime.fromisoformat(last).timestamp()
            except ValueError:
                elapsed = REWAKE_MIN_SECONDS
            if elapsed < REWAKE_MIN_SECONDS:
                retry = int(REWAKE_MIN_SECONDS - elapsed) + 1
                raise HTTPException(429, "woken recently", headers={"Retry-After": str(retry)})
            item["last_wake_at"] = now_iso()
            item["wake_count"] = int(item.get("wake_count") or 1) + 1
            store.save(items)
        run_background(wake, dict(item))
        return {"ok": True, "item": item}

    @app.get("/api/muse-chat/replies")
    def replies(
        source: Optional[str] = None,
        include_acked: bool = False,
        limit: int = Query(default=20, ge=1, le=100),
        principal: Principal = Depends(require_any),
    ) -> dict[str, Any]:
        wanted = scoped(principal, source)
        with store.lock:
            items = [
                i
                for i in store.load()
                if i["status"] == "done" and (include_acked or not i["acked"]) and i["source"] in wanted
            ]
        items.sort(key=lambda i: i["replied_at"] or "")
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    @app.post("/api/muse-chat/ack")
    def ack(body: AckBody, principal: Principal = Depends(require_any)) -> dict[str, Any]:
        ids = set(body.ids or [])
        if body.id:
            ids.add(body.id)
        if not ids:
            raise HTTPException(422, "id or ids required")
        acked = 0
        with store.lock:
            items = store.load()
            for item in items:
                if item["id"] in ids and not item["acked"] and item["source"] in principal.sources:
                    item["acked"] = True
                    acked += 1
            store.save(items)
        return {"ok": True, "acked": acked}

    @app.get("/api/chat/history")
    def chat_history(
        source: str = Query(...),
        limit: int = Query(default=50, ge=1, le=100),
        principal: Principal = Depends(require_any),
    ) -> dict[str, Any]:
        """개별 대화 탭용: 한 AI 와의 1:1 대화를 ack 여부와 상관없이 시간순으로 돌려준다."""
        if source not in HISTORY_SOURCES:
            raise HTTPException(422, f"unknown source: {source}")
        if source not in principal.sources:
            raise HTTPException(403, "source not allowed for this key")
        with store.lock:
            items = [i for i in store.load() if i["source"] == source and not i.get("meeting_id")]
        items.sort(key=lambda i: i["created_at"])
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    @app.get("/api/agent-chat/feed")
    def feed(limit: int = Query(default=100, ge=1, le=100), principal: Principal = Depends(require_any)) -> dict[str, Any]:
        with store.lock:
            items = sorted(
                (i for i in store.load() if i["source"] in principal.sources), key=lambda i: i["created_at"]
            )
        return {"count": len(items[-limit:]), "items": items[-limit:]}

    return app


app = create_app()

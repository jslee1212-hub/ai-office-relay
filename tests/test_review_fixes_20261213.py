"""클로드 검토(2026-12-13) 수정 사항 테스트.

1 처리기별 키 권한  2 백업 덮어쓰기 방지  3 요청 제한 키  4 정리 정책  6 실패 닫기·다시 깨우기
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as m

MUSE, PICKLE, GROK, LEGACY = "k-muse-0123456789", "k-pickle-0123456789", "k-grok-0123456789", "k-legacy-0123456789"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("MUSE_API_KEY", MUSE)
    monkeypatch.setenv("PICKLE_API_KEY", PICKLE)
    monkeypatch.setenv("GROKBOT_API_KEY", GROK)
    monkeypatch.setenv("RELAY_SHARED_KEY", LEGACY)
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret")
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "1000")
    for name in ("GITHUB_GIST_ID", "GITHUB_GIST_TOKEN", "SNAPSHOT_GIST_ID", "GITHUB_TOKEN",
                 "GROKBOT_WEBHOOK_URL", "GROKBOT_WEBHOOK_SECRET", "TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(m, "run_background", lambda fn, *a: fn(*a))
    return tmp_path


def client() -> TestClient:
    return TestClient(m.create_app())


def k(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def owner() -> dict[str, str]:
    token, _ = m.issue_session_token("owner@example.com")
    return {"Authorization": f"Bearer {token}"}


def send(c: TestClient, source: str, headers=None, **extra):
    body = {"message": "질문", "source": source, **extra}
    return c.post("/api/muse-chat/send", json=body, headers=headers or owner())


# ---------------------------------------------------------------- 1 키 권한
def test_processor_key_cannot_send_to_grokbot(env):
    c = client()
    for key in (MUSE, PICKLE, GROK, LEGACY):
        assert send(c, "grokbot", k(key)).status_code == 403


def test_owner_can_send_to_grokbot(env):
    c = client()
    assert send(c, "grokbot").status_code == 200


def test_pickle_key_sees_only_pickle(env):
    c = client()
    send(c, "grokbot")
    send(c, "pickle")
    send(c, "web")
    r = c.get("/api/muse-chat/pending", headers=k(PICKLE))
    assert {i["source"] for i in r.json()["items"]} == {"pickle"}
    assert c.get("/api/muse-chat/pending?source=grokbot", headers=k(PICKLE)).status_code == 403
    feed = c.get("/api/agent-chat/feed", headers=k(PICKLE)).json()["items"]
    assert {i["source"] for i in feed} == {"pickle"}
    assert c.get("/api/chat/history?source=grokbot", headers=k(PICKLE)).status_code == 403


def test_legacy_key_cannot_touch_grokbot_items(env):
    c = client()
    item = send(c, "grokbot").json()["item"]
    assert c.get("/api/muse-chat/pending?source=grokbot", headers=k(LEGACY)).status_code == 403
    assert c.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "x"}, headers=k(LEGACY)).status_code == 403
    # 이전 기간에는 뮤즈·피클 일은 그대로 된다
    assert c.get("/api/muse-chat/pending?source=pickle", headers=k(LEGACY)).status_code == 200


def test_grokbot_key_reads_and_replies_own_items(env):
    c = client()
    item = send(c, "grokbot").json()["item"]
    pend = c.get("/api/muse-chat/pending?source=grokbot", headers=k(GROK)).json()
    assert [i["id"] for i in pend["items"]] == [item["id"]]
    r = c.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "답"}, headers=k(GROK))
    assert r.status_code == 200 and r.json()["item"]["status"] == "done"


def test_muse_key_can_start_meeting_but_pickle_cannot(env):
    c = client()
    assert send(c, "agent-room", k(MUSE), meeting_turns=4).status_code == 200
    assert send(c, "agent-room", k(PICKLE), meeting_turns=4).status_code == 403


def test_meeting_flow_with_scoped_keys(env):
    c = client()
    first = send(c, "agent-room", meeting_turns=3).json()["item"]
    r1 = c.post("/api/muse-chat/reply", json={"id": first["id"], "reply": "뮤즈 의견"}, headers=k(MUSE)).json()
    assert r1["next"]["source"] == "pickle"
    r2 = c.post("/api/muse-chat/reply", json={"id": r1["next"]["id"], "reply": "피클 의견"}, headers=k(PICKLE)).json()
    assert r2["next"]["source"] == "agent-room"


def test_wrong_key_is_401(env):
    assert client().get("/api/muse-chat/pending", headers=k("nope")).status_code == 401


# ---------------------------------------------------------------- 2 백업 덮어쓰기 방지
def test_corrupt_file_blocks_writes_without_gist(env):
    (env / "state.json").write_text("{broken", encoding="utf-8")
    c = client()
    r = send(c, "web")
    assert r.status_code == 503
    assert list(env.glob("state.json.corrupt.*")), "깨진 파일은 옆으로 옮겨 둔다"


def test_corrupt_file_restores_from_gist(env, monkeypatch):
    monkeypatch.setenv("GITHUB_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "t")
    saved = [m.new_item("예전 기록", "web")]
    monkeypatch.setattr(m.Store, "_restore_snapshot", lambda self: list(saved))
    monkeypatch.setattr(m.Store, "_snapshot", staticmethod(lambda cfg, payload: None))
    (env / "state.json").write_text("{broken", encoding="utf-8")
    c = client()
    assert send(c, "web").status_code == 200
    data = json.loads((env / "state.json").read_text(encoding="utf-8"))
    assert [i["message"] for i in data][0] == "예전 기록"


def test_missing_file_and_restore_failure_is_503_not_empty(env, monkeypatch):
    monkeypatch.setenv("GITHUB_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "t")
    uploads = []
    monkeypatch.setattr(m.Store, "_restore_snapshot", lambda self: None)
    monkeypatch.setattr(m.Store, "_snapshot", staticmethod(lambda cfg, payload: uploads.append(payload)))
    c = client()
    assert send(c, "web").status_code == 503
    assert uploads == [], "복원 실패 상태로 Gist 를 덮어쓰면 안 된다"


def test_empty_gist_is_a_valid_restore(env, monkeypatch):
    monkeypatch.setenv("GITHUB_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "t")
    monkeypatch.setattr(m.Store, "_restore_snapshot", lambda self: [])
    monkeypatch.setattr(m.Store, "_snapshot", staticmethod(lambda cfg, payload: None))
    assert send(client(), "web").status_code == 200


def test_shrink_guard_skips_backup(env, monkeypatch):
    monkeypatch.setenv("GITHUB_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "t")
    uploads = []
    monkeypatch.setattr(m.Store, "_snapshot", staticmethod(lambda cfg, payload: uploads.append(len(json.loads(payload)))))
    store = m.Store()
    store.save([m.new_item(f"q{n}", "web") for n in range(20)])
    store.save([m.new_item("q", "web")])
    assert uploads == [20]
    assert store.backup_blocked is True


# ---------------------------------------------------------------- 3 요청 제한
def test_rate_limit_buckets_per_forwarded_ip(env, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    c = client()
    a = {"X-Forwarded-For": "1.1.1.1, 10.0.0.1", **owner()}
    b = {"X-Forwarded-For": "2.2.2.2, 10.0.0.1", **owner()}
    assert [c.get("/api/agent-chat/feed", headers=a).status_code for _ in range(3)] == [200, 200, 429]
    assert c.get("/api/agent-chat/feed", headers=b).status_code == 200


def test_rate_limit_buckets_per_key(env, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "1")
    c = client()
    assert c.get("/api/agent-chat/feed", headers=owner()).status_code == 200
    assert c.get("/api/agent-chat/feed", headers=owner()).status_code == 429
    assert c.get("/api/muse-chat/signal", headers=k(MUSE)).status_code == 200, "사람 한도와 처리기 한도는 따로"


# ---------------------------------------------------------------- 4 정리 정책
def _done(item, **kw):
    item.update(status="done", reply="r", replied_at=item["created_at"], **kw)
    return item


def test_prune_drops_unacked_meeting_items(env):
    items = [_done(m.new_item("x", "agent-room", meeting_id="m1", turn_index=1)) for _ in range(m.MAX_ITEMS + 10)]
    assert len(m.Store.prune(items)) == m.MAX_ITEMS


def test_prune_drops_old_unacked_but_keeps_recent_and_pending(env):
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="milliseconds")
    olds = [_done(m.new_item("old", "web")) for _ in range(5)]
    for i in olds:
        i["created_at"] = i["replied_at"] = old
    recent = [_done(m.new_item("new", "web")) for _ in range(m.MAX_ITEMS)]
    pend = [m.new_item("wait", "pickle")]
    kept = m.Store.prune(olds + recent + pend)
    assert len(kept) == m.MAX_ITEMS + 1
    assert all(i["message"] != "old" for i in kept)
    assert any(i["status"] == "pending" for i in kept)


# ---------------------------------------------------------------- 6 실패 닫기·다시 깨우기
def test_fail_closes_item_and_stops_meeting(env):
    c = client()
    first = send(c, "agent-room", meeting_turns=4).json()["item"]
    r = c.post("/api/muse-chat/fail", json={"id": first["id"], "reason": "뮤즈 응답 없음"}, headers=k(MUSE))
    assert r.status_code == 200
    item = r.json()["item"]
    assert item["status"] == "done" and item["failed"] is True and item["reply"].startswith("[처리 실패]")
    assert c.get("/api/muse-chat/pending", headers=k(PICKLE)).json()["count"] == 0
    assert c.post("/api/muse-chat/fail", json={"id": first["id"], "reason": "x"}, headers=k(PICKLE)).status_code == 403


def test_rewake_rules(env, monkeypatch):
    monkeypatch.setenv("GROKBOT_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setenv("GROKBOT_WEBHOOK_SECRET", "s")
    sent = []
    monkeypatch.setattr(m, "post_grokbot_webhook", lambda item: sent.append(item["id"]) or True)
    c = client()
    item = send(c, "grokbot").json()["item"]
    assert sent == [item["id"]]
    # 처리기 키로는 못 누른다, 10분 안에는 429
    assert c.post("/api/muse-chat/rewake", json={"id": item["id"]}, headers=k(GROK)).status_code == 401
    assert c.post("/api/muse-chat/rewake", json={"id": item["id"]}, headers=owner()).status_code == 429
    # 10분이 지난 것으로 만든 뒤에는 한 번 더 보낸다
    data = json.loads((env / "state.json").read_text(encoding="utf-8"))
    data[0]["last_wake_at"] = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
    (env / "state.json").write_text(json.dumps(data), encoding="utf-8")
    r = c.post("/api/muse-chat/rewake", json={"id": item["id"]}, headers=owner())
    assert r.status_code == 200 and r.json()["item"]["wake_count"] == 2
    assert sent == [item["id"], item["id"]]
    web = send(c, "web").json()["item"]
    assert c.post("/api/muse-chat/rewake", json={"id": web["id"]}, headers=owner()).status_code == 422


def test_email_verified_must_be_true(env, monkeypatch):
    monkeypatch.setattr(m, "verify_google_credential", lambda cred: {"email": "owner@example.com"})
    assert client().post("/api/auth/google", json={"credential": "x"}).status_code == 401
    monkeypatch.setattr(m, "verify_google_credential", lambda cred: {"email": "owner@example.com", "email_verified": True})
    assert client().post("/api/auth/google", json={"credential": "x"}).status_code == 200


def test_health_reports_backup_block_flag(env):
    body = client().get("/health?verbose=true").json()
    assert body["gist_backup_blocked"] is False


# ---------------------------------------------------------------- 7 클로드 창
CLAUDE = "k-claude-0123456789"


def test_claude_only_owner_can_send_and_trigger_fires_once(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_API_KEY", CLAUDE)
    monkeypatch.setenv("CLAUDE_TRIGGER_URL", "https://example.invalid/fire")
    monkeypatch.setenv("CLAUDE_TRIGGER_TOKEN", "tok")
    fired = []
    monkeypatch.setattr(m, "post_claude_trigger", lambda item: fired.append(item["id"]) or True)
    c = client()
    for key in (MUSE, PICKLE, GROK, LEGACY, CLAUDE):
        assert send(c, "claude", k(key)).status_code == 403
    item = send(c, "claude", channel="chat").json()["item"]
    assert fired == [item["id"]]
    assert c.get("/api/muse-chat/pending?source=claude", headers=k(GROK)).status_code == 403
    pend = c.get("/api/muse-chat/pending?source=claude", headers=k(CLAUDE)).json()
    assert [i["id"] for i in pend["items"]] == [item["id"]]
    r = c.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "클로드 답"}, headers=k(CLAUDE))
    assert r.status_code == 200
    hist = c.get("/api/chat/history?source=claude", headers=owner()).json()["items"]
    assert hist[0]["reply"] == "클로드 답"
    assert c.post("/api/muse-chat/rewake", json={"id": item["id"]}, headers=owner()).status_code == 409


def test_claude_trigger_payload(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_TRIGGER_URL", "https://example.invalid/fire")
    monkeypatch.setenv("CLAUDE_TRIGGER_TOKEN", "tok")
    monkeypatch.setenv("CLAUDE_TRIGGER_EXTRA_HEADERS", '{"x-test": "1"}')
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout):
        seen["url"], seen["headers"], seen["body"] = req.full_url, dict(req.header_items()), json.loads(req.data)
        return Resp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert m.post_claude_trigger(m.new_item("내일 일정 알려 줘", "claude")) is True
    assert seen["headers"]["Authorization"] == "Bearer tok" and seen["headers"]["X-test"] == "1"
    assert "item_id:" in seen["body"]["text"] and "내일 일정 알려 줘" in seen["body"]["text"]


def test_claude_trigger_failure_does_not_retry(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_TRIGGER_URL", "https://example.invalid/fire")
    monkeypatch.setenv("CLAUDE_TRIGGER_TOKEN", "tok")
    calls = []

    def boom(req, timeout):
        calls.append(1)
        raise OSError("down")

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    c = client()
    r = send(c, "claude")
    assert r.status_code == 200 and calls == [1]
    assert r.json()["item"]["status"] == "pending"

import json
import os
from datetime import datetime, timedelta, timezone
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main as relay

KEY = "test-shared-key-0123456789"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("RELAY_SHARED_KEY", KEY)
    monkeypatch.setenv("SESSION_SECRET", "unit-test-session-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id.apps.googleusercontent.com")
    monkeypatch.setenv("ALLOWED_EMAILS", "Owner@Example.com, family@example.com")
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://me.github.io")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "1000")
    for name in ("SNAPSHOT_GIST_ID", "GITHUB_TOKEN", "GITHUB_GIST_ID", "GITHUB_GIST_TOKEN",
                 "GROKBOT_WEBHOOK_URL", "GROKBOT_WEBHOOK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture()
def client(env):
    return TestClient(relay.create_app())


KEYH = {"X-API-Key": KEY}
# [C-1213-02] 그록봇 항목은 GROKBOT_API_KEY 로만 읽고 답한다(공용 키는 web·agent-room·pickle 만).
GROK_KEY = "test-grokbot-key-0123456789"
GROKH = {"X-API-Key": GROK_KEY}


def fake_google(monkeypatch, claims):
    def _verify(credential):
        if credential == "bad":
            raise ValueError("bad token")
        return claims

    monkeypatch.setattr(relay, "verify_google_credential", _verify)


def login(client, monkeypatch, email="owner@example.com"):
    fake_google(monkeypatch, {"email": email, "email_verified": True, "name": "N"})
    res = client.post("/api/auth/google", json={"credential": "good"})
    assert res.status_code == 200, res.text
    return {"Authorization": "Bearer " + res.json()["token"]}


def run_meeting(client, turns):
    sent = client.post("/api/muse-chat/send", json={"message": "주제 A", "meeting_turns": turns}, headers=KEYH)
    assert sent.status_code == 200
    seen = []
    while True:
        pend = client.get("/api/muse-chat/pending", headers=KEYH).json()["items"]
        if not pend:
            break
        assert len(pend) == 1
        item = pend[0]
        seen.append(item)
        out = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": f"의견{item['turn_index']}"}, headers=KEYH)
        assert out.status_code == 200
    return seen


# ------------------------------------------------------------------ basics
def test_health(client):
    assert client.get("/health").json() == {"ok": True}


# ------------------------------------------------------------------ google auth
def test_google_login_allowed_case_insensitive(client, monkeypatch):
    fake_google(monkeypatch, {"email": "OWNER@example.COM", "email_verified": True})
    res = client.post("/api/auth/google", json={"credential": "good"})
    assert res.status_code == 200
    body = res.json()
    assert body["email"] == "owner@example.com"
    assert abs(body["expires_at"] - (time.time() + 30 * 24 * 3600)) < 30
    feed = client.get("/api/agent-chat/feed", headers={"Authorization": "Bearer " + body["token"]})
    assert feed.status_code == 200


def test_google_login_disallowed_email(client, monkeypatch):
    fake_google(monkeypatch, {"email": "stranger@example.com", "email_verified": True})
    assert client.post("/api/auth/google", json={"credential": "good"}).status_code == 403


def test_google_login_bad_credential_and_unverified(client, monkeypatch):
    fake_google(monkeypatch, {"email": "owner@example.com", "email_verified": True})
    assert client.post("/api/auth/google", json={"credential": "bad"}).status_code == 401
    fake_google(monkeypatch, {"email": "owner@example.com", "email_verified": False})
    assert client.post("/api/auth/google", json={"credential": "good"}).status_code == 401


def test_bad_session_returns_401(client, monkeypatch):
    headers = login(client, monkeypatch)
    assert client.get("/api/agent-chat/feed", headers=headers).status_code == 200
    token = headers["Authorization"][7:]
    for bad in ("garbage", token[:-3] + "xxx", token.split(".")[0] + ".AAAA"):
        res = client.get("/api/agent-chat/feed", headers={"Authorization": "Bearer " + bad})
        assert res.status_code == 401
    assert client.get("/api/agent-chat/feed").status_code == 401


def test_session_ttl_is_30_days(client, monkeypatch):
    assert relay.SESSION_TTL_DEFAULT_SECONDS == 30 * 24 * 3600 == 2592000
    monkeypatch.delenv("SESSION_TTL_SECONDS", raising=False)
    headers = login(client, monkeypatch)
    token, exp = relay.issue_session_token("owner@example.com")
    assert abs(exp - (time.time() + 2592000)) < 5
    # 29일 뒤에도 유효, 31일 뒤에는 만료
    assert relay.verify_session_token(token, now=time.time() + 29 * 86400) == "owner@example.com"
    assert relay.verify_session_token(token, now=time.time() + 31 * 86400) is None
    assert headers


def test_session_ttl_env_override(client, monkeypatch):
    monkeypatch.setenv("SESSION_TTL_SECONDS", "3600")
    _, exp = relay.issue_session_token("owner@example.com", now=1_000_000)
    assert exp == 1_000_000 + 3600
    monkeypatch.setenv("SESSION_TTL_SECONDS", "bogus")
    _, exp = relay.issue_session_token("owner@example.com", now=1_000_000)
    assert exp == 1_000_000 + 2592000


def test_expired_session_rejected(client, monkeypatch):
    token, _ = relay.issue_session_token("owner@example.com", now=time.time() - 31 * 86400)
    assert client.get("/api/agent-chat/feed", headers={"Authorization": "Bearer " + token}).status_code == 401
    old_day, _ = relay.issue_session_token("owner@example.com", now=time.time() - 25 * 3600)
    assert client.get("/api/agent-chat/feed", headers={"Authorization": "Bearer " + old_day}).status_code == 200


def test_session_secret_derived_from_shared_key(client, monkeypatch):
    monkeypatch.delenv("SESSION_SECRET")
    token, _ = relay.issue_session_token("owner@example.com")
    assert relay.verify_session_token(token) == "owner@example.com"


# ------------------------------------------------------------------ api key
def test_api_key_auth(client):
    assert client.get("/api/muse-chat/signal").status_code == 401
    assert client.get("/api/muse-chat/signal", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/muse-chat/pending", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/muse-chat/reply", json={"id": "x", "reply": "y"}).status_code == 401
    assert client.get("/api/muse-chat/signal", headers=KEYH).status_code == 200
    # 세션 토큰은 뮤즈/피클 전용 엔드포인트에는 쓸 수 없다
    assert client.get("/api/muse-chat/pending").status_code == 401


def test_no_shared_key_configured_denies(client, monkeypatch):
    monkeypatch.delenv("RELAY_SHARED_KEY")
    assert client.get("/api/muse-chat/signal", headers={"X-API-Key": ""}).status_code == 401


# ------------------------------------------------------------------ send / items
def test_send_single_and_item_fields(client, monkeypatch):
    headers = login(client, monkeypatch)
    res = client.post("/api/muse-chat/send", json={"message": "안녕", "source": "pickle"}, headers=headers)
    item = res.json()["item"]
    assert set(item) == {
        "id", "message", "source", "status", "reply", "created_at", "replied_at", "acked",
        "meeting_id", "topic", "turn_index", "max_turns", "turns_left",
    }
    assert item["source"] == "pickle" and item["status"] == "pending" and item["meeting_id"] is None
    assert item["acked"] is False and item["reply"] is None and item["replied_at"] is None
    default = client.post("/api/muse-chat/send", json={"message": "x"}, headers=KEYH).json()["item"]
    assert default["source"] == "web"
    assert client.post("/api/muse-chat/send", json={"message": "x", "source": "nope"}, headers=KEYH).status_code == 422
    assert client.post("/api/muse-chat/send", json={"message": "x"}).status_code == 401


@pytest.mark.parametrize("turns", [0, -1, 31, 100])  # [2단계] 상한 10 → 30
def test_meeting_turns_out_of_range_422(client, turns):
    res = client.post("/api/muse-chat/send", json={"message": "x", "meeting_turns": turns}, headers=KEYH)
    assert res.status_code == 422
    assert client.get("/api/muse-chat/pending", headers=KEYH).json()["count"] == 0


@pytest.mark.parametrize("turns", [1, 2, 10, 30])
def test_meeting_turns_boundaries_ok(client, turns):
    assert client.post("/api/muse-chat/send", json={"message": "x", "meeting_turns": turns}, headers=KEYH).status_code == 200


def test_meeting_start_fields(client):
    item = client.post(
        "/api/muse-chat/send", json={"message": "주제", "source": "web", "meeting_turns": 4}, headers=KEYH
    ).json()["item"]
    assert item["source"] == "agent-room"
    assert item["topic"] == "주제" and item["turn_index"] == 1
    assert item["max_turns"] == 4 and item["turns_left"] == 3 and item["meeting_id"]


# ------------------------------------------------------------------ auto meeting
def test_four_turn_meeting_alternates_and_ends(client):
    seen = run_meeting(client, 4)
    assert [i["source"] for i in seen] == ["agent-room", "pickle", "agent-room", "pickle"]
    assert [i["turn_index"] for i in seen] == [1, 2, 3, 4]
    assert [i["turns_left"] for i in seen] == [3, 2, 1, 0]
    assert len({i["meeting_id"] for i in seen}) == 1
    assert seen[1]["message"] == "[자동 회의 2/4] 주제 A\n\n직전 의견:\n의견1"
    assert seen[3]["message"] == "[자동 회의 4/4] 주제 A\n\n직전 의견:\n의견3"
    feed = client.get("/api/agent-chat/feed", headers=KEYH).json()["items"]
    assert len(feed) == 4 and all(i["status"] == "done" for i in feed)
    assert client.get("/api/muse-chat/signal", headers=KEYH).json()["has_pending"] is False


def test_meeting_from_pickle_source_alternation(client):
    # 다음 소스 규칙: web/agent-room -> pickle, pickle -> agent-room
    assert relay.next_source("web") == "pickle"
    assert relay.next_source("agent-room") == "pickle"
    assert relay.next_source("pickle") == "agent-room"


def test_duplicate_reply_does_not_spawn_extra_turn(client):
    client.post("/api/muse-chat/send", json={"message": "t", "meeting_turns": 4}, headers=KEYH)
    first = client.get("/api/muse-chat/pending", headers=KEYH).json()["items"][0]
    r1 = client.post("/api/muse-chat/reply", json={"id": first["id"], "reply": "a"}, headers=KEYH).json()
    assert r1["next"]["turn_index"] == 2
    r2 = client.post("/api/muse-chat/reply", json={"id": first["id"], "reply": "again"}, headers=KEYH)
    assert r2.status_code == 200 and r2.json()["duplicate"] is True and r2.json()["next"] is None
    assert r2.json()["item"]["reply"] == "a"
    feed = client.get("/api/agent-chat/feed", headers=KEYH).json()["items"]
    assert len(feed) == 2
    assert client.get("/api/muse-chat/pending", headers=KEYH).json()["count"] == 1


def test_pending_turn_guard(client, env):
    client.post("/api/muse-chat/send", json={"message": "t", "meeting_turns": 4}, headers=KEYH)
    first = client.get("/api/muse-chat/pending", headers=KEYH).json()["items"][0]
    # 같은 회의에 pending 턴이 이미 있는 상태를 강제로 만든다
    state_path = Path(os.environ["STATE_FILE"])
    items = json.loads(state_path.read_text())
    ghost = dict(items[0], id="ghost", turn_index=2, source="pickle", turns_left=2)
    items.append(ghost)
    state_path.write_text(json.dumps(items))
    res = client.post("/api/muse-chat/reply", json={"id": first["id"], "reply": "a"}, headers=KEYH).json()
    assert res["next"] is None
    feed = client.get("/api/agent-chat/feed", headers=KEYH).json()["items"]
    assert len(feed) == 2


def test_reply_unknown_id_404_and_single_question_no_handoff(client):
    assert client.post("/api/muse-chat/reply", json={"id": "nope", "reply": "x"}, headers=KEYH).status_code == 404
    item = client.post("/api/muse-chat/send", json={"message": "q"}, headers=KEYH).json()["item"]
    res = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "a"}, headers=KEYH).json()
    assert res["next"] is None and res["item"]["status"] == "done" and res["item"]["replied_at"]


def test_ten_turn_meeting_terminates(client):
    seen = run_meeting(client, 10)
    assert len(seen) == 10 and seen[-1]["turns_left"] == 0


# ------------------------------------------------------------------ signal / pending / replies / ack
def test_signal_pending_source_filters(client):
    for src in ("web", "agent-room", "pickle"):
        client.post("/api/muse-chat/send", json={"message": src, "source": src}, headers=KEYH)
    sig = client.get("/api/muse-chat/signal", headers=KEYH).json()
    assert sig["has_pending"] and sig["pending_count"] == 3
    assert sig["pending_sources"] == ["agent-room", "pickle", "web"]
    sig = client.get("/api/muse-chat/signal?source=pickle", headers=KEYH).json()
    assert sig == {"has_pending": True, "pending_count": 1, "pending_sources": ["pickle"]}
    both = client.get("/api/muse-chat/pending?source=web,agent-room", headers=KEYH).json()
    assert sorted(i["source"] for i in both["items"]) == ["agent-room", "web"]
    only = client.get("/api/muse-chat/pending?source=pickle", headers=KEYH).json()
    assert [i["source"] for i in only["items"]] == ["pickle"]
    assert client.get("/api/muse-chat/pending?source=bogus", headers=KEYH).status_code == 422


def test_replies_and_ack(client, monkeypatch):
    headers = login(client, monkeypatch)
    item = client.post("/api/muse-chat/send", json={"message": "q"}, headers=headers).json()["item"]
    assert client.get("/api/muse-chat/replies", headers=headers).json()["items"] == []
    client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "a"}, headers=KEYH)
    got = client.get("/api/muse-chat/replies", headers=headers).json()["items"]
    assert [i["id"] for i in got] == [item["id"]] and got[0]["reply"] == "a"
    assert client.post("/api/muse-chat/ack", json={"id": item["id"]}, headers=headers).json()["acked"] == 1
    assert client.get("/api/muse-chat/replies", headers=headers).json()["items"] == []
    assert len(client.get("/api/muse-chat/replies?include_acked=true", headers=KEYH).json()["items"]) == 1
    assert client.post("/api/muse-chat/ack", json={}, headers=headers).status_code == 422
    assert client.post("/api/muse-chat/ack", json={"id": item["id"]}).status_code == 401
    feed = client.get("/api/agent-chat/feed", headers=headers).json()["items"]
    assert feed[0]["acked"] is True


def test_feed_chronological_and_read_only(client):
    for n in range(3):
        client.post("/api/muse-chat/send", json={"message": f"m{n}"}, headers=KEYH)
    feed = client.get("/api/agent-chat/feed", headers=KEYH).json()["items"]
    assert [i["message"] for i in feed] == ["m0", "m1", "m2"]
    assert client.post("/api/agent-chat/feed", headers=KEYH).status_code == 405


# ------------------------------------------------------------------ storage
def test_atomic_state_file_and_prune(client, env):
    for n in range(105):
        item = client.post("/api/muse-chat/send", json={"message": f"m{n}"}, headers=KEYH).json()["item"]
        if n < 50:
            client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "r"}, headers=KEYH)
            client.post("/api/muse-chat/ack", json={"id": item["id"]}, headers=KEYH)
    state = json.loads((env / "state.json").read_text())
    assert len(state) == 100  # acked+done 만 잘려 나간다
    assert sum(1 for i in state if i["status"] == "pending") == 55  # pending 은 모두 보존
    assert not list(env.glob("*.tmp"))


def test_prune_keeps_unacked_and_pending_even_over_limit():
    items = []
    for n in range(120):
        items.append(
            # [C-1213-02] 14일(RETENTION_DAYS) 안의 완료 항목이라야 ack 안 됐을 때 남는다 -> 최근 시각으로 만든다
            {"id": str(n), "status": "pending" if n % 2 else "done", "acked": False,
             "created_at": (datetime.now(timezone.utc) + timedelta(seconds=n)).isoformat(timespec="milliseconds")}
        )
    assert len(relay.Store.prune(items)) == 120


def test_save_uses_os_replace(client, monkeypatch):
    calls = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (calls.append((a, b)), real(a, b))[1])
    client.post("/api/muse-chat/send", json={"message": "x"}, headers=KEYH)
    assert calls and calls[0][0].endswith(".tmp") and calls[0][1] == os.environ["STATE_FILE"]


def test_state_default_path(monkeypatch):
    monkeypatch.delenv("STATE_FILE", raising=False)
    assert relay.state_file_path() == "/tmp/ai_office_state.json"


# ------------------------------------------------------------------ rate limit / cors
def test_rate_limit_429_with_retry_after(env, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "3")
    client = TestClient(relay.create_app())
    codes = [client.get("/api/muse-chat/signal", headers=KEYH).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    res = client.get("/api/muse-chat/signal", headers=KEYH)
    assert res.status_code == 429 and int(res.headers["Retry-After"]) >= 1
    assert client.get("/health").status_code == 200  # health 는 제한하지 않는다


def test_cors_origins_from_env(client):
    ok = client.options(
        "/api/agent-chat/feed",
        headers={"Origin": "https://me.github.io", "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "authorization"},
    )
    assert ok.headers.get("access-control-allow-origin") == "https://me.github.io"
    bad = client.options(
        "/api/agent-chat/feed",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in bad.headers


# ------------------------------------------------------------------ project hygiene / scripts
def test_render_yaml_plan_free_and_no_secret_values():
    text = (ROOT / "render.yaml").read_text()
    assert "plan: free" in text and "starter" not in text.lower()
    assert "sync: false" in text


def test_no_hardcoded_secrets_in_sources():
    for path in [*ROOT.glob("app/*.py"), *ROOT.glob("scripts/*.py"), *ROOT.glob("scripts/*.sh")]:
        text = path.read_text()
        assert "ghp_" not in text and "github_pat_" not in text and "AIza" not in text, path


def test_scripts_read_env_only(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("muse_relay", ROOT / "scripts" / "muse_relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("RELAY_SHARED_KEY", raising=False)
    with pytest.raises(SystemExit):
        mod.main(["signal"])


@pytest.fixture()
def live_server(env):
    import socket
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(relay.create_app(), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def test_check_sh_idle_is_silent_and_prints_pending(live_server):
    import urllib.request

    script = str(ROOT / "scripts" / "check.sh")
    envv = {**os.environ, "RELAY_URL": live_server, "RELAY_SHARED_KEY": KEY}

    def post(body):
        req = urllib.request.Request(
            live_server + "/api/muse-chat/send", data=json.dumps(body).encode(), method="POST",
            headers={"X-API-Key": KEY, "Content-Type": "application/json"},
        )
        return json.loads(urllib.request.urlopen(req).read())

    idle = subprocess.run(["bash", script], env=envv, capture_output=True, text=True)
    assert idle.returncode == 0 and idle.stdout == "" and idle.stderr == ""
    post({"message": "for web", "source": "web"})
    idle = subprocess.run(["bash", script], env=envv, capture_output=True, text=True)
    assert idle.returncode == 0 and idle.stdout == ""  # pickle 대기 없음 -> 조용히 종료
    post({"message": "for pickle", "source": "pickle"})
    busy = subprocess.run(["bash", script], env=envv, capture_output=True, text=True)
    data = json.loads(busy.stdout)
    assert data["count"] == 1 and data["items"][0]["source"] == "pickle"
    missing = subprocess.run(["bash", script], env={k: v for k, v in envv.items() if k != "RELAY_URL"}, capture_output=True, text=True)
    assert missing.returncode != 0 and missing.stdout == ""


def test_muse_relay_cli_against_live_server(live_server, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("muse_relay2", ROOT / "scripts" / "muse_relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.environ["RELAY_URL"], os.environ["RELAY_SHARED_KEY"] = live_server, KEY
    try:
        sent = mod.call("POST", "/api/muse-chat/send", body={"message": "hi", "source": "pickle"})
        assert mod.main(["signal"]) == 0
        assert json.loads(capsys.readouterr().out)["has_pending"] is True
        assert mod.main(["pending", "--source", "pickle"]) == 0
        assert json.loads(capsys.readouterr().out)["count"] == 1
        assert mod.main(["reply", sent["item"]["id"], "답"]) == 0
        assert json.loads(capsys.readouterr().out)["item"]["status"] == "done"
        assert mod.main(["feed"]) == 0
        assert json.loads(capsys.readouterr().out)["count"] == 1
    finally:
        del os.environ["RELAY_URL"], os.environ["RELAY_SHARED_KEY"]


# ------------------------------------------------------------------ grokbot source + webhook
import hashlib  # noqa: E402
import hmac  # noqa: E402


class _FakeResp:
    def __init__(self, body=b"{}"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture()
def sync_bg(monkeypatch):
    monkeypatch.setattr(relay, "run_background", lambda fn, *args: fn(*args))


def _capture_urlopen(monkeypatch, fail=False):
    calls = []

    def _urlopen(req, timeout=None):
        calls.append({"url": req.full_url, "data": req.data, "headers": dict(req.header_items()),
                      "method": req.get_method(), "timeout": timeout})
        if fail:
            raise OSError("boom")
        return _FakeResp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    return calls


def test_grokbot_source_created_without_webhook(client, sync_bg, monkeypatch):
    monkeypatch.setenv("GROKBOT_API_KEY", GROK_KEY)
    hdr = login(client, monkeypatch)  # [C-1213-02] 그록봇에게는 재성님 로그인으로만 보낸다
    calls = _capture_urlopen(monkeypatch)
    res = client.post("/api/muse-chat/send", json={"message": "안녕 그록봇", "source": "grokbot"}, headers=hdr)
    assert res.status_code == 200
    assert res.json()["item"]["source"] == "grokbot"
    assert calls == []  # 웹훅 환경변수가 없으면 보내지 않는다
    pend = client.get("/api/muse-chat/pending?source=grokbot", headers=GROKH).json()
    assert pend["count"] == 1
    # 공용 키로는 그록봇 항목을 콕 집어 볼 수 없다
    assert client.get("/api/muse-chat/pending?source=grokbot", headers=KEYH).status_code == 403
    # 기존 피클/뮤즈 대기열에는 섞이지 않는다
    assert client.get("/api/muse-chat/pending?source=pickle", headers=KEYH).json()["count"] == 0
    assert client.get("/api/muse-chat/pending?source=web,agent-room", headers=KEYH).json()["count"] == 0


def test_grokbot_webhook_signed_and_sent_exactly_once(client, sync_bg, monkeypatch):
    secret = "whsec-unit-test"
    monkeypatch.setenv("GROKBOT_WEBHOOK_URL", "https://hooks.example.test/grokbot")
    monkeypatch.setenv("GROKBOT_WEBHOOK_SECRET", secret)
    hdr = login(client, monkeypatch)  # [C-1213-02]
    calls = _capture_urlopen(monkeypatch)
    res = client.post("/api/muse-chat", json={"message": "질문", "source": "grokbot"}, headers=hdr)
    assert res.status_code == 200
    item = res.json()["item"]
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://hooks.example.test/grokbot"
    assert call["method"] == "POST"
    assert call["timeout"] == 5
    headers = {k.lower(): v for k, v in call["headers"].items()}
    assert headers["content-type"] == "application/json"
    sig_header = headers["x-ai-office-signature"]
    parts = dict(p.split("=", 1) for p in sig_header.split(","))
    assert set(parts) == {"t", "v1"} and parts["t"].isdigit()
    expected = hmac.new(secret.encode(), f"{parts['t']}.".encode() + call["data"], hashlib.sha256).hexdigest()
    assert parts["v1"] == expected
    payload = json.loads(call["data"])
    assert payload == {"event": "grokbot_pending", "id": item["id"], "source": "grokbot",
                       "created_at": item["created_at"]}
    # 다른 source 는 웹훅을 부르지 않는다
    client.post("/api/muse-chat/send", json={"message": "x", "source": "pickle"}, headers=KEYH)
    client.post("/api/muse-chat/send", json={"message": "x", "source": "web"}, headers=KEYH)
    assert len(calls) == 1


def test_grokbot_webhook_failure_no_retry_and_still_200(client, sync_bg, monkeypatch):
    monkeypatch.setenv("GROKBOT_WEBHOOK_URL", "https://hooks.example.test/grokbot")
    monkeypatch.setenv("GROKBOT_WEBHOOK_SECRET", "s")
    monkeypatch.setenv("GROKBOT_API_KEY", GROK_KEY)
    hdr = login(client, monkeypatch)  # [C-1213-02]
    calls = _capture_urlopen(monkeypatch, fail=True)
    res = client.post("/api/muse-chat/send", json={"message": "질문", "source": "grokbot"}, headers=hdr)
    assert res.status_code == 200 and res.json()["ok"] is True
    assert len(calls) == 1  # 실패해도 다시 보내지 않는다
    assert client.get("/api/muse-chat/pending?source=grokbot", headers=GROKH).json()["count"] == 1


def test_sign_webhook_format():
    out = relay.sign_webhook("k", b'{"a":1}', timestamp="1700000000")
    exp = hmac.new(b"k", b'1700000000.{"a":1}', hashlib.sha256).hexdigest()
    assert out == f"t=1700000000,v1={exp}"


# ------------------------------------------------------------------ chat history
def test_chat_history_keeps_acked_and_orders(client, monkeypatch):
    monkeypatch.setenv("GROKBOT_API_KEY", GROK_KEY)
    hdr = login(client, monkeypatch)  # [C-1213-02] 그록봇에게는 로그인으로 보내고, 답·ack 는 그록봇 키로
    ids = []
    for n in range(3):
        r = client.post("/api/muse-chat/send", json={"message": f"q{n}", "source": "grokbot", "channel": "chat"},
                        headers=hdr)
        ids.append(r.json()["item"]["id"])
        time.sleep(0.002)
    client.post("/api/muse-chat/send", json={"message": "다른 AI", "source": "pickle"}, headers=KEYH)
    client.post("/api/muse-chat/send", json={"message": "회의", "meeting_turns": 4}, headers=KEYH)
    client.post("/api/muse-chat/reply", json={"id": ids[0], "reply": "a0"}, headers=GROKH)
    client.post("/api/muse-chat/ack", json={"id": ids[0]}, headers=GROKH)
    hist = client.get("/api/chat/history?source=grokbot&limit=50", headers=hdr).json()
    assert [i["id"] for i in hist["items"]] == ids
    first = hist["items"][0]
    assert first["status"] == "done" and first["acked"] is True and first["reply"] == "a0"
    assert first["channel"] == "chat"
    assert hist["items"][1]["status"] == "pending"
    # X-API-Key 도 허용, limit 은 최근 것만
    lim = client.get("/api/chat/history?source=grokbot&limit=2", headers=GROKH).json()
    assert client.get("/api/chat/history?source=grokbot", headers=KEYH).status_code == 403
    assert [i["id"] for i in lim["items"]] == ids[1:]
    assert client.get("/api/chat/history?source=pickle", headers=KEYH).json()["count"] == 1
    web = client.get("/api/chat/history?source=agent-room", headers=KEYH).json()
    assert web["count"] == 0  # 자동 회의 항목은 개별 대화에 섞지 않는다


def test_chat_history_auth_and_validation(client):
    assert client.get("/api/chat/history?source=grokbot").status_code == 401
    assert client.get("/api/chat/history?source=nope", headers=KEYH).status_code == 422


def test_health_verbose_flags_only(client, monkeypatch):
    assert client.get("/health").json() == {"ok": True}
    monkeypatch.setenv("GITHUB_GIST_ID", "gid123")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "tok-secret-value")
    body = client.get("/health?verbose=1").json()
    assert body == {"ok": True, "gist_backup": True, "gist_backup_blocked": False, "grokbot_webhook": False,
                    "claude_trigger": False, "meetings_backup_blocked": False, "agents_file_ok": True,
                    "agents": {"web": True, "pickle": True, "grokbot": False, "claude": False, "gemini": False, "agy": False,
                               "jaeho": False, "link": False}}  # [2단계] 명부 상태
    assert "tok-secret-value" not in json.dumps(body) and "gid123" not in json.dumps(body)


# ------------------------------------------------------------------ gist backup / restore
def test_gist_backup_contains_all_items_and_restore(env, sync_bg, monkeypatch):
    monkeypatch.setenv("GITHUB_GIST_ID", "gist-abc")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "tok")
    # [C-1213-02] Gist 복원이 실패하면 503 이므로, 처음부터 빈 백업 파일이 있는 Gist 로 시작한다
    gist_store = {"ai_office_state.json": {"content": "[]"}}

    def _urlopen(req, timeout=None):
        assert req.full_url == "https://api.github.com/gists/gist-abc"
        assert req.get_header("Authorization") == "Bearer tok"
        if req.get_method() == "PATCH":
            gist_store.update(json.loads(req.data)["files"])
            return _FakeResp()
        return _FakeResp(json.dumps({"files": gist_store}).encode())

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    c = TestClient(relay.create_app())
    hdr = login(c, monkeypatch)  # [C-1213-02] 그록봇 전송·전체 피드는 재성님 로그인으로
    c.post("/api/muse-chat/send", json={"message": "그록봇 질문", "source": "grokbot"}, headers=hdr)
    c.post("/api/muse-chat/send", json={"message": "피클 질문", "source": "pickle"}, headers=KEYH)
    c.post("/api/muse-chat/send", json={"message": "회의 주제", "meeting_turns": 4}, headers=KEYH)
    backed = json.loads(gist_store["ai_office_state.json"]["content"])
    assert {i["source"] for i in backed} == {"grokbot", "pickle", "agent-room"}
    assert any(i.get("meeting_id") for i in backed)

    # 서버가 재시작되어 상태 파일이 사라지면 Gist 에서 되살린다
    os.remove(env / "state.json")
    c2 = TestClient(relay.create_app())
    feed = c2.get("/api/agent-chat/feed", headers=hdr).json()
    assert feed["count"] == 3
    assert c2.get("/api/chat/history?source=grokbot", headers=hdr).json()["count"] == 1


def test_gist_legacy_env_names_still_work(env, monkeypatch):
    monkeypatch.setenv("SNAPSHOT_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert relay.gist_backup_enabled() is True


def test_gist_snapshot_coalesces_in_order(env, monkeypatch):
    sent = []
    monkeypatch.setattr(relay.Store, "_snapshot", staticmethod(lambda cfg, payload: sent.append(payload)))
    monkeypatch.setenv("GITHUB_GIST_ID", "g")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "t")
    queued = []
    monkeypatch.setattr(relay, "run_background", lambda fn, *a: queued.append((fn, a)))
    st = relay.Store()
    st._snapshot_async([{"n": 1}])
    st._snapshot_async([{"n": 2}])
    st._snapshot_async([{"n": 3}])
    assert len(queued) == 1  # 워커는 하나만
    fn, a = queued[0]
    fn(*a)
    assert sent == [json.dumps([{"n": 3}])]  # 최신 상태만 올린다

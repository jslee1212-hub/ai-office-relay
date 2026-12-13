import json
import os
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
    for name in ("SNAPSHOT_GIST_ID", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture()
def client(env):
    return TestClient(relay.create_app())


KEYH = {"X-API-Key": KEY}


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


@pytest.mark.parametrize("turns", [0, -1, 11, 100])
def test_meeting_turns_out_of_range_422(client, turns):
    res = client.post("/api/muse-chat/send", json={"message": "x", "meeting_turns": turns}, headers=KEYH)
    assert res.status_code == 422
    assert client.get("/api/muse-chat/pending", headers=KEYH).json()["count"] == 0


@pytest.mark.parametrize("turns", [1, 2, 10])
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
            {"id": str(n), "status": "pending" if n % 2 else "done", "acked": False, "created_at": f"{n:04d}"}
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

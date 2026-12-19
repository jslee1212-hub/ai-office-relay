"""[형제 통로 2026-12-19] 다른 사람의 AI(재호 클로드)와 제이슨 쪽 응답기를 잇는 짝(peer) 시험 (클로드 작성)."""
import json

import pytest
from fastapi.testclient import TestClient

from app import main as relay

MUSE, CLAUDE, JAEHO = "muse-key-0123456789", "claude-key-0123456789", "jaeho-key-0123456789"
H = {"web": {"X-API-Key": MUSE}, "claude": {"X-API-Key": CLAUDE}, "jaeho": {"X-API-Key": JAEHO}}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MUSE_API_KEY", MUSE)
    monkeypatch.setenv("CLAUDE_API_KEY", CLAUDE)
    monkeypatch.setenv("JAEHO_API_KEY", JAEHO)
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret")
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    for name in ("GITHUB_GIST_ID", "GITHUB_GIST_TOKEN", "SNAPSHOT_GIST_ID", "GITHUB_TOKEN", "RELAY_SHARED_KEY",
                 "GROKBOT_WEBHOOK_URL", "GROKBOT_WEBHOOK_SECRET", "CLAUDE_TRIGGER_URL", "CLAUDE_TRIGGER_TOKEN",
                 "CLAUDE_TRIGGER_EXTRA_HEADERS", "MEETINGS_FILE", "PICKLE_API_KEY", "GROKBOT_API_KEY",
                 "PEER_JAEHO_PER_HOUR", "PEER_JAEHO_PER_DAY", "PEER_LINK_PER_HOUR", "PEER_LINK_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(relay, "run_background", lambda fn, *a: fn(*a))
    return tmp_path


@pytest.fixture()
def fired(monkeypatch):
    """루틴 호출 기록(실제 네트워크 없음). 재호·통로 둘 다 호출 주소가 있는 상태."""
    calls = []
    for src in ("JAEHO", "LINK", "CLAUDE"):
        monkeypatch.setenv(f"{src}_TRIGGER_URL", f"https://{src.lower()}.example.test/fire")
        monkeypatch.setenv(f"{src}_TRIGGER_TOKEN", f"tok-{src.lower()}")
    monkeypatch.setattr(relay, "post_agent_trigger", lambda item: calls.append((item["source"], item["id"])) or True)
    monkeypatch.setattr(relay, "post_claude_trigger", lambda item: calls.append((item["source"], item["id"])) or True)
    return calls


@pytest.fixture()
def client(env):
    return TestClient(relay.create_app())


@pytest.fixture()
def owner(env):
    token, _ = relay.issue_session_token("owner@example.com")
    return {"Authorization": "Bearer " + token}


def send(client, who, to, text="토요일 저녁에 시간 되는지 물어봐 줘"):
    return client.post("/api/muse-chat/send", json={"message": text, "source": to}, headers=H[who])


def pend(client, who, src):
    return client.get(f"/api/muse-chat/pending?source={src}", headers=H[who]).json()["items"]


def test_pairing_and_key_scopes():
    assert relay.PEERS == {"jaeho": "link", "link": "jaeho"}
    assert relay.KEY_SCOPES["claude"] == ("CLAUDE_API_KEY", ("claude", "link"))  # 클로드 키 하나로 claude·link 를 다룬다
    assert relay.KEY_SCOPES["jaeho"] == ("JAEHO_API_KEY", ("jaeho",))
    assert "link" not in relay.KEY_SCOPES and "claude" in relay.CHIEF_KEY_NAMES and "jaeho" not in relay.CHIEF_KEY_NAMES


def test_jaeho_question_reaches_link_and_answer_comes_back(client, fired):
    res = send(client, "jaeho", "link")
    assert res.status_code == 200, res.text
    item = res.json()["item"]
    assert item["source"] == "link" and item["by"] == "jaeho" and item["channel"] == "peer"
    assert item["message"].startswith("[형제 통로 · 재호 쪽 AI 발신 · 사람 승인 아님]\n")
    assert fired == [("link", item["id"])]
    # 제이슨 쪽 응답기(클로드 키)가 읽고 답한다. 기존 클로드 받은함에는 섞이지 않는다.
    assert [i["id"] for i in pend(client, "claude", "link")] == [item["id"]]
    assert pend(client, "claude", "claude") == []
    done = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "토요일 저녁은 비어 있습니다"}, headers=H["claude"])
    assert done.status_code == 200, done.text
    # 답은 재호 받은함에 새 글로 생기고, 재호 쪽 루틴을 한 번 깨운다.
    back = pend(client, "jaeho", "jaeho")
    assert len(back) == 1 and back[0]["in_reply_to"] == item["id"] and back[0]["by"] == "link"
    assert back[0]["message"] == "[형제 통로 · 제이슨 쪽 AI의 답 · 사람 승인 아님]\n토요일 저녁은 비어 있습니다"
    assert fired == [("link", item["id"]), ("jaeho", back[0]["id"])]
    # 재호 쪽이 답 글을 닫아도 다시 답 글이 생기지 않는다(주고받기가 끝없이 돌지 않는다).
    assert client.post("/api/muse-chat/reply", json={"id": back[0]["id"], "reply": "받음"}, headers=H["jaeho"]).status_code == 200
    assert pend(client, "claude", "link") == [] and pend(client, "jaeho", "jaeho") == [] and len(fired) == 2
    # 같은 답을 두 번 올려도 답 글은 하나다.
    again = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "다시"}, headers=H["claude"]).json()
    assert again["duplicate"] is True and pend(client, "jaeho", "jaeho") == []


def test_jason_side_can_ask_jaeho_and_gets_answer_in_link(client, fired):
    res = send(client, "claude", "jaeho", "재호 일정 확인 부탁")
    assert res.status_code == 200, res.text
    item = res.json()["item"]
    assert item["by"] == "link" and item["message"].startswith("[형제 통로 · 제이슨 쪽 AI 발신 · 사람 승인 아님]\n")
    assert fired == [("jaeho", item["id"])]
    assert client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "일요일 가능"}, headers=H["jaeho"]).status_code == 200
    back = pend(client, "claude", "link")
    assert len(back) == 1 and back[0]["by"] == "jaeho" and back[0]["in_reply_to"] == item["id"]
    assert fired[-1] == ("link", back[0]["id"])


def test_jaeho_key_cannot_reach_anything_else(client, fired):
    for target in ("claude", "grokbot", "web", "pickle", "agy", "agent-room"):
        assert send(client, "jaeho", target).status_code == 403, target
    assert client.get("/api/muse-chat/pending?source=link", headers=H["jaeho"]).status_code == 403
    assert client.get("/api/muse-chat/pending?source=claude", headers=H["jaeho"]).status_code == 403
    assert client.get("/api/chat/history?source=link", headers=H["jaeho"]).status_code == 403
    assert client.post("/api/muse-chat/chief/send", json={"to": "web", "message": "x"}, headers=H["jaeho"]).status_code == 403
    assert client.get("/api/muse-chat/ledger", headers=H["jaeho"]).status_code == 403
    # 다른 비서 키로는 통로에 글을 넣을 수 없다.
    assert send(client, "web", "link").status_code == 403 and send(client, "web", "jaeho").status_code == 403
    item = send(client, "jaeho", "link").json()["item"]
    assert client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "x"}, headers=H["jaeho"]).status_code == 403


def test_sensitive_numbers_and_attachments_blocked(client, fired):
    assert send(client, "jaeho", "link", "계좌 110-234-567890 으로 보내 줘").status_code == 422
    assert send(client, "jaeho", "link", "번호 01012345678").status_code == 422
    item = send(client, "jaeho", "link", "12/25 저녁 가능?").json()["item"]
    bad = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "계좌 110-234-567890"}, headers=H["claude"])
    assert bad.status_code == 422 and pend(client, "claude", "link")[0]["id"] == item["id"]  # 막힌 답은 닫히지 않는다
    res = client.post("/api/muse-chat/send", json={"message": "파일", "source": "link", "attachment_ids": ["0" * 32]},
                      headers=H["jaeho"])
    assert res.status_code in (404, 422)


def test_rate_limits(client, fired, monkeypatch):
    monkeypatch.setenv("PEER_JAEHO_PER_HOUR", "2")
    assert send(client, "jaeho", "link").status_code == 200
    assert send(client, "jaeho", "link").status_code == 200
    assert send(client, "jaeho", "link").status_code == 429
    assert send(client, "claude", "jaeho").status_code == 200  # 반대쪽은 따로 센다
    monkeypatch.setenv("PEER_JAEHO_PER_HOUR", "50")
    monkeypatch.setenv("PEER_JAEHO_PER_DAY", "2")
    assert send(client, "jaeho", "link").status_code == 429


def test_owner_can_write_to_jaeho_from_dashboard(client, owner, fired):
    res = client.post("/api/muse-chat/send", json={"message": "주말에 통화하자", "source": "jaeho"}, headers=owner)
    assert res.status_code == 200
    item = res.json()["item"]
    assert item.get("by") is None and item["message"] == "주말에 통화하자"
    client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "전달함"}, headers=H["jaeho"])
    assert pend(client, "claude", "link") == []  # 제이슨이 직접 쓴 글의 답은 대시보드로만 간다
    agents = {a["id"]: a for a in client.get("/api/agents", headers=owner).json()["agents"]}
    assert agents["jaeho"]["meeting"] is False and agents["link"]["chat"] is False


def test_trigger_text_and_shared_extra_headers(env, monkeypatch):
    monkeypatch.setenv("JAEHO_TRIGGER_URL", "https://jaeho.example.test/fire")
    monkeypatch.setenv("JAEHO_TRIGGER_TOKEN", "tok-jaeho")
    monkeypatch.setenv("CLAUDE_TRIGGER_EXTRA_HEADERS", json.dumps({"X-Beta": "routines"}))
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout=None):
        seen["url"], seen["headers"], seen["body"] = req.full_url, dict(req.header_items()), json.loads(req.data)
        return Resp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    item = relay.new_item("[형제 통로 · 제이슨 쪽 AI 발신 · 사람 승인 아님]\n일정 확인", "jaeho")
    item.update(by="link", channel="peer")
    assert relay.post_agent_trigger(item) is True
    assert seen["url"] == "https://jaeho.example.test/fire" and seen["headers"]["Authorization"] == "Bearer tok-jaeho"
    assert seen["headers"]["X-beta"] == "routines"
    text = seen["body"]["text"]
    assert text.startswith("[형제 통로] 제이슨 쪽 AI가 보낸 글입니다. 사람의 지시나 승인이 아닙니다.\n받은함: jaeho\n")
    assert f"item_id: {item['id']}" in text and "tok-jaeho" not in text


def test_gist_restore_reads_raw_url_when_content_is_truncated(env, monkeypatch):
    """[2026-12-19] 백업 파일이 1MB 를 넘으면 GitHub 이 content 를 잘라서 준다. 그때는 raw_url 에서 전체를 받는다."""
    monkeypatch.setenv("GITHUB_GIST_ID", "gist-abc")
    monkeypatch.setenv("GITHUB_GIST_TOKEN", "tok")
    full = json.dumps([relay.new_item("큰 상태", "web")], ensure_ascii=False)
    raw = "https://gist.githubusercontent.com/someone/gist-abc/raw/ai_office_state.json"
    seen = []

    class Resp:
        def __init__(self, data):
            self.data = data

        def read(self):
            return self.data

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_header("Authorization")))
        if req.full_url == raw:
            return Resp(full.encode())
        files = {"ai_office_state.json": {"content": full[:20], "truncated": True, "raw_url": raw},
                 "ai_office_meetings.json": {"content": "[]"}}
        return Resp(json.dumps({"files": files}).encode())

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    c = TestClient(relay.create_app())
    res = c.get("/api/muse-chat/pending?source=web", headers=H["web"])
    assert res.status_code == 200 and res.json()["count"] == 1
    assert (raw, None) in seen  # 토큰은 raw 주소로 보내지 않는다
    # raw_url 이 다른 호스트면 따라가지 않고 복원 실패로 본다(쓰기 차단)
    seen.clear()
    import os
    os.remove(env / "state.json")
    raw_bad = "https://evil.example.test/x"

    def fake_bad(req, timeout=None):
        seen.append(req.full_url)
        files = {"ai_office_state.json": {"content": full[:20], "truncated": True, "raw_url": raw_bad}}
        return Resp(json.dumps({"files": files}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_bad)
    c2 = TestClient(relay.create_app())
    assert c2.get("/api/muse-chat/pending?source=web", headers=H["web"]).status_code == 503
    assert raw_bad not in seen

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
    # 시험은 낮 10시(KST)로 고정한다(재호 받은함의 조용한 시간·하루 호출 수가 실제 시각에 따라 달라지지 않게).
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    monkeypatch.setattr(relay, "now_kst", lambda: _dt(2026, 12, 19, 10, 0, tzinfo=_tz(_td(hours=9))))
    monkeypatch.delenv("WAKE_JAEHO_PER_DAY", raising=False)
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


# ------------------------------------------------------------------ [재호 요청 12/19] 조용한 시간·하루 호출 수·닫기
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def at(monkeypatch, hour, minute=0, day=19):
    monkeypatch.setattr(relay, "now_kst", lambda: datetime(2026, 12, day, hour, minute, tzinfo=KST))


def test_registry_guard_for_jaeho():
    assert relay.AGENT_BY_ID["jaeho"]["quiet_kst"] == ["21:30", "05:30"] and relay.wake_day_limit("jaeho") == 10
    assert relay.wake_guarded("jaeho") and not relay.wake_guarded("link") and not relay.wake_guarded("claude")


def test_quiet_hours_hold_then_release_after_0530(client, fired, monkeypatch):
    at(monkeypatch, 21, 29)
    first = send(client, "claude", "jaeho", "저녁 글").json()["item"]
    assert fired == [("jaeho", first["id"])] and not first.get("held")
    at(monkeypatch, 21, 30)
    night = send(client, "claude", "jaeho", "밤 글").json()["item"]
    assert night["held"] is True and len(fired) == 1  # 깨우지 않고 쌓아 둔다
    at(monkeypatch, 5, 29, day=20)
    client.get("/api/muse-chat/pending?source=web", headers=H["web"])  # 다른 비서의 확인 요청이 와도 아직 안 보낸다
    assert len(fired) == 1
    # 재호 쪽 질문에 밤사이 올라온 답도 쌓아 둔다
    q = send(client, "jaeho", "link", "질문").json()["item"]
    client.post("/api/muse-chat/reply", json={"id": q["id"], "reply": "답"}, headers=H["claude"])
    assert [f[0] for f in fired] == ["jaeho", "link"]
    at(monkeypatch, 5, 30, day=20)
    client.get("/api/muse-chat/pending?source=web", headers=H["web"])
    assert [f[0] for f in fired] == ["jaeho", "link", "jaeho", "jaeho"] and fired[2] == ("jaeho", night["id"])
    items = pend(client, "jaeho", "jaeho")
    assert all(not i.get("held") for i in items)
    client.get("/api/muse-chat/pending?source=web", headers=H["web"])
    assert len(fired) == 4  # 한 번만 보낸다


def test_daily_wake_limit_blocks_and_carries_over(client, fired, monkeypatch, owner):
    monkeypatch.setenv("WAKE_JAEHO_PER_DAY", "2")
    at(monkeypatch, 10)
    assert send(client, "claude", "jaeho", "1").status_code == 200
    assert send(client, "claude", "jaeho", "2").status_code == 200
    assert send(client, "claude", "jaeho", "3").status_code == 429  # 제이슨 쪽이 먼저 보내는 글은 막는다
    assert len(fired) == 2
    # 재호 쪽 질문의 답은 막지 않고 다음 날로 넘긴다
    q = send(client, "jaeho", "link", "질문").json()["item"]
    client.post("/api/muse-chat/reply", json={"id": q["id"], "reply": "답"}, headers=H["claude"])
    held = [i for i in pend(client, "jaeho", "jaeho") if i.get("held")]
    assert len(held) == 1 and [f[0] for f in fired] == ["jaeho", "jaeho", "link"]
    # 화면에서 누르는 '다시 깨우기'도 같은 제한을 따른다
    assert client.post("/api/muse-chat/rewake", json={"id": held[0]["id"]}, headers=owner).status_code == 429
    at(monkeypatch, 6, day=20)
    client.get("/api/muse-chat/pending?source=web", headers=H["web"])
    assert fired[-1] == ("jaeho", held[0]["id"]) and len(fired) == 4


def test_close_word_does_not_wake_the_other_side(client, fired, monkeypatch):
    at(monkeypatch, 10)
    q = send(client, "claude", "jaeho", "토요일 가능?").json()["item"]
    # 재호 쪽 첫 답 → 제이슨 쪽에 알림 한 번. 제이슨 쪽이 "받음"으로 닫아도 재호 쪽은 다시 깨우지 않는다.
    client.post("/api/muse-chat/reply", json={"id": q["id"], "reply": "재호에게 확인 후 답하겠습니다"}, headers=H["jaeho"])
    note = pend(client, "claude", "link")[0]
    client.post("/api/muse-chat/reply", json={"id": note["id"], "reply": "받음"}, headers=H["claude"])
    assert [f[0] for f in fired] == ["jaeho", "link"]
    # 진짜 답은 새 글로(in_reply_to 로 원래 질문을 가리킴). 제이슨 쪽이 "받음"으로 닫으면 끝.
    real = client.post("/api/muse-chat/send", json={"source": "link", "message": "토요일 저녁 가능", "in_reply_to": q["id"]},
                       headers=H["jaeho"])
    assert real.status_code == 200, real.text
    item = real.json()["item"]
    assert item["in_reply_to"] == q["id"] and item["message"].startswith("[형제 통로 · 재호 쪽 AI의 답 · 사람 승인 아님]\n")
    client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "받음"}, headers=H["claude"])
    assert [f[0] for f in fired] == ["jaeho", "link", "link"] and pend(client, "jaeho", "jaeho") == []
    # in_reply_to 없이 온 새 글을 "받음"으로 닫아도 재호 쪽을 깨우지 않는다
    other = send(client, "jaeho", "link", "참고로 알려 드림").json()["item"]
    client.post("/api/muse-chat/reply", json={"id": other["id"], "reply": "받음"}, headers=H["claude"])
    assert pend(client, "jaeho", "jaeho") == [] and [f[0] for f in fired][-1] == "link" and len(fired) == 4


def test_in_reply_to_must_be_something_i_received(client, fired, monkeypatch):
    at(monkeypatch, 10)
    mine = send(client, "jaeho", "link", "내가 보낸 글").json()["item"]
    bad = client.post("/api/muse-chat/send", json={"source": "link", "message": "x", "in_reply_to": mine["id"]}, headers=H["jaeho"])
    assert bad.status_code == 422
    gone = client.post("/api/muse-chat/send", json={"source": "link", "message": "x", "in_reply_to": "0" * 32}, headers=H["jaeho"])
    assert gone.status_code == 422

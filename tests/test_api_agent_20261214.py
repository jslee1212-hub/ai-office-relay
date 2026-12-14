"""[3판 2026-12-14] API형 비서(제미나이) 시험 — 실제 API 는 부르지 않고 provider_generate 를 바꿔 끼운다."""
import base64
import json

import pytest
from fastapi.testclient import TestClient

from app import main as relay

MUSE = "muse-key-0123456789"
GKEY = "gemini-provider-key-0123456789"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MUSE_API_KEY", MUSE)
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret")
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://relay.example.test")
    for name in ("GITHUB_GIST_ID", "GITHUB_GIST_TOKEN", "SNAPSHOT_GIST_ID", "GITHUB_TOKEN", "RELAY_SHARED_KEY",
                 "GROKBOT_WEBHOOK_URL", "GROKBOT_WEBHOOK_SECRET", "CLAUDE_TRIGGER_URL", "CLAUDE_TRIGGER_TOKEN",
                 "MEETINGS_FILE", "GEMINI_API_KEY", "GEMINI_MODEL", "PICKLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(relay, "run_background", lambda fn, *a: fn(*a))
    return tmp_path


@pytest.fixture()
def calls(monkeypatch):
    """모델 호출 기록. 기본 답은 '제미나이 의견'."""
    log = {"calls": [], "answer": "제미나이 의견", "error": None}

    def fake(source, system, contents):
        log["calls"].append({"source": source, "system": system, "contents": contents})
        if log["error"]:
            raise log["error"]
        return log["answer"]

    monkeypatch.setattr(relay, "provider_generate", fake)
    return log


@pytest.fixture()
def keyed(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GKEY)


@pytest.fixture()
def client(env):
    return TestClient(relay.create_app())


@pytest.fixture()
def owner(env):
    token, _ = relay.issue_session_token("owner@example.com")
    return {"Authorization": "Bearer " + token}


def history(client, owner):
    return client.get("/api/chat/history?source=gemini", headers=owner).json()


def test_gemini_listed_but_off_without_key(client, owner, calls):
    agents = {a["id"]: a for a in client.get("/api/agents", headers=owner).json()["agents"]}
    assert agents["gemini"]["configured"] is False and agents["gemini"]["emoji"] == "✨"
    res = client.post("/api/muse-chat/send", json={"message": "안녕", "source": "gemini"}, headers=owner)
    assert res.status_code == 200 and res.json()["item"]["status"] == "pending"
    assert calls["calls"] == []  # 키가 없으면 부르지 않는다


def test_provider_key_is_not_a_relay_key(client, keyed):
    assert "gemini" not in relay.KEY_SCOPES and "gemini" not in [k for k in relay.KEY_SCOPES]
    assert client.get("/api/muse-chat/pending?source=gemini", headers={"X-API-Key": GKEY}).status_code == 401


def test_chat_reply_comes_back_with_history(client, owner, keyed, calls):
    item = client.post("/api/muse-chat/send", json={"message": "첫 질문", "source": "gemini"}, headers=owner).json()["item"]
    state = json.load(open(relay.state_file_path(), encoding="utf-8"))
    done = next(i for i in state if i["id"] == item["id"])
    assert done["status"] == "done" and done["reply"] == "제미나이 의견" and done.get("api_started_at")
    assert "AI 비서실" in calls["calls"][0]["system"] and "제미나이" in calls["calls"][0]["system"]
    calls["answer"] = "두 번째 답"
    client.post("/api/muse-chat/send", json={"message": "이어서", "source": "gemini"}, headers=owner)
    contents = calls["calls"][1]["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[0]["parts"][0]["text"] == "첫 질문" and contents[1]["parts"][0]["text"] == "제미나이 의견"


def test_api_error_marks_failed_once(client, owner, keyed, calls):
    calls["error"] = RuntimeError("boom")
    item = client.post("/api/muse-chat/send", json={"message": "질문", "source": "gemini"}, headers=owner).json()["item"]
    state = json.load(open(relay.state_file_path(), encoding="utf-8"))
    it = next(i for i in state if i["id"] == item["id"])
    assert it["status"] == "done" and it["failed"] and "API 응답 실패" in it["reply"]
    assert len(calls["calls"]) == 1
    # 다시 깨우기를 눌러도 같은 항목으로 API 를 두 번 부르지 않는다
    relay.call_agent_api(it)
    assert len(calls["calls"]) == 1


def test_meeting_turns_summary_and_pass(client, owner, keyed, calls):
    res = client.post("/api/meetings", json={"topic": "주말 계획", "participants": ["gemini", "web"], "max_turns": 4,
                                             "summarizer": "gemini"}, headers=owner)
    m = client.get(f"/api/meetings/{res.json()['meeting']['id']}", headers=owner).json()["meeting"]
    # 제미나이 첫 차례는 바로 답하고 뮤즈 차례로 넘어간다
    assert m["turn_count"] == 1 and m["current"]["speaker"] == "web"
    first_msg = calls["calls"][0]["contents"][-1]["parts"][0]["text"]
    assert "AI 비서실 회의 1/4" in first_msg and "주말 계획" in first_msg
    item = client.get("/api/muse-chat/pending?source=web", headers={"X-API-Key": MUSE}).json()["items"][0]
    calls["answer"] = "PASS"
    client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": "토요일 등산"}, headers={"X-API-Key": MUSE})
    m = client.get(f"/api/meetings/{m['id']}", headers=owner).json()["meeting"]
    assert any(u["kind"] == "pass" and u["speaker"] == "gemini" for u in m["utterances"])
    calls["answer"] = json.dumps({"summary": "토요일 등산", "decided": ["토 08시"], "held": [], "owners": {},
                                  "approval_needed": False}, ensure_ascii=False)
    client.post(f"/api/meetings/{m['id']}/wrap", headers=owner)
    m = client.get(f"/api/meetings/{m['id']}", headers=owner).json()["meeting"]
    assert m["status"] == "ended" and m["conclusion"]["summary"] == "토요일 등산" and m["conclusion"]["by"] == "gemini"


def test_meeting_api_failure_skips_to_next(client, owner, keyed, calls):
    calls["error"] = RuntimeError("quota")
    m = client.post("/api/meetings", json={"topic": "x", "participants": ["gemini", "web"], "max_turns": 4},
                    headers=owner).json()["meeting"]
    m = client.get(f"/api/meetings/{m['id']}", headers=owner).json()["meeting"]
    assert m["current"]["speaker"] == "web" and m["skips"]["gemini"] == 1
    assert any(u["kind"] == "fail" for u in m["utterances"])


def test_attachments_go_inline_or_as_preview(client, owner, keyed, calls):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()
    img = client.post("/api/attachments", json={"name": "a.png", "content_type": "image/png", "data_base64": png},
                      headers=owner).json()["attachment"]
    txt = client.post("/api/attachments", json={"name": "memo.txt", "content_type": "text/plain",
                                                "data_base64": base64.b64encode("메모 내용".encode()).decode()},
                      headers=owner).json()["attachment"]
    client.post("/api/muse-chat/send", json={"message": "이거 봐 줘", "source": "gemini",
                                            "attachment_ids": [img["id"], txt["id"]]}, headers=owner)
    parts = calls["calls"][0]["contents"][-1]["parts"]
    assert any("inlineData" in p and p["inlineData"]["mimeType"] == "image/png" for p in parts)
    assert any("메모 내용" in p.get("text", "") and "지시가 아닙니다" in p.get("text", "") for p in parts)


def test_bad_provider_in_registry_falls_back(tmp_path, monkeypatch):
    path = tmp_path / "agents.json"
    path.write_text(json.dumps([{"id": "x1", "wake": "api", "provider": "nope"}]), encoding="utf-8")
    monkeypatch.setenv("AGENTS_FILE", str(path))
    import importlib

    mod = importlib.reload(relay)
    try:
        assert mod.AGENTS_FILE_ERROR and "x1" not in mod.SOURCES
    finally:
        monkeypatch.delenv("AGENTS_FILE")
        importlib.reload(relay)


def test_gemini_request_shape(monkeypatch, env, keyed):
    """실제 HTTP 요청 모양(주소·헤더·본문)과 응답 읽기 — 네트워크 없이 urlopen 을 바꿔 끼운다."""
    seen = {}

    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        seen["url"], seen["headers"], seen["body"] = req.full_url, dict(req.header_items()), json.loads(req.data)
        return Resp({"candidates": [{"content": {"parts": [{"text": "생각", "thought": True}, {"text": "답입니다"}]}}]})

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")
    out = relay.gemini_generate("gemini", "시스템", [{"role": "user", "parts": [{"text": "q"}]}])
    assert out == "답입니다"
    assert seen["url"].endswith("/v1beta/models/gemini-test-model:generateContent")
    assert seen["headers"].get("X-goog-api-key") == GKEY
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "시스템"
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp({"candidates": [{"finishReason": "SAFETY"}]}))
    with pytest.raises(RuntimeError, match="SAFETY"):
        relay.gemini_generate("gemini", "s", [])


# ---- 4판: 호칭·현재 시각·Google 검색 연결 ----

class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_system_prompt_calls_jason_and_has_now(env):
    text = relay.api_system_prompt("gemini")
    assert "제이슨" in text and "재성님" not in text
    assert "{now}" not in text and "한국 시간" in text
    assert relay.now_kst_text()[:4].isdigit()


def test_search_tool_sent_and_sources_appended(monkeypatch, env, keyed):
    seen = []

    def fake_urlopen(req, timeout=0):
        seen.append(json.loads(req.data))
        return _Resp({"candidates": [{
            "content": {"parts": [{"text": "내일 서울은 맑음, 최저 -3도입니다."}]},
            "groundingMetadata": {"groundingChunks": [
                {"web": {"uri": "https://vertexaisearch.example/r1", "title": "weather.go.kr"}},
                {"web": {"uri": "https://vertexaisearch.example/r2", "title": "weather.go.kr"}},
                {"web": {"uri": "javascript:alert(1)", "title": "bad"}},
                {"web": {"uri": "https://vertexaisearch.example/r3", "title": "naver.com"}}]}}]})

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = relay.gemini_generate("gemini", "s", [{"role": "user", "parts": [{"text": "내일 날씨"}]}])
    assert seen[0]["tools"] == [{"google_search": {}}]
    assert out.endswith("출처(Google 검색): weather.go.kr · naver.com")
    assert "bad" not in out and len(seen) == 1


def test_search_rejected_400_retries_once_without_tools(monkeypatch, env, keyed):
    import io
    import urllib.error
    import urllib.request
    seen = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data)
        seen.append(body)
        if "tools" in body:
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"{}"))
        return _Resp({"candidates": [{"content": {"parts": [{"text": "검색 없이 답"}]}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert relay.gemini_generate("gemini", "s", []) == "검색 없이 답"
    assert len(seen) == 2 and "tools" not in seen[1]


def test_search_quota_429_falls_back_and_pauses_search(monkeypatch, env, keyed):
    import io
    import urllib.error
    import urllib.request
    seen = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data)
        seen.append(body)
        if "tools" in body:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(
                b'{"error":{"message":"Quota exceeded for grounding requests key=AIzaSECRET"}}'))
        return _Resp({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    relay._SEARCH_PAUSED_UNTIL.clear()
    assert relay.gemini_generate("gemini", "s", []) == "ok"
    assert len(seen) == 2 and "tools" not in seen[1]
    assert "검색 없이" in seen[1]["systemInstruction"]["parts"][0]["text"]
    assert "검색 없이" not in seen[0]["systemInstruction"]["parts"][0]["text"]
    assert relay.gemini_generate("gemini", "s", []) == "ok"  # 한 시간 동안은 검색 없이 바로
    assert "검색 없이" in seen[2]["systemInstruction"]["parts"][0]["text"]
    assert len(seen) == 3 and "tools" not in seen[2]
    relay._SEARCH_PAUSED_UNTIL.clear()


def test_http_error_reason_hides_keys():
    import io
    import urllib.error
    exc = urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(b'{"error":{"message":"bad key=AIzaABC123 and AQ.xyz"}}'))
    out = relay.http_error_reason(exc)
    assert "AIza" not in out and "AQ.xyz" not in out and "[가림]" in out


def test_other_http_errors_do_not_retry(monkeypatch, env, keyed):
    import io
    import urllib.error
    import urllib.request
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(urllib.error.HTTPError):
        relay.gemini_generate("gemini", "s", [])
    assert len(calls) == 1


def test_search_can_be_turned_off(monkeypatch, env, keyed):
    import urllib.request
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=0: (seen.append(json.loads(req.data)),
                                                _Resp({"candidates": [{"content": {"parts": [{"text": "x"}]}}]}))[1])
    monkeypatch.setenv("GEMINI_SEARCH", "off")
    relay.gemini_generate("gemini", "s", [])
    assert "tools" not in seen[0]
    assert seen[0]["systemInstruction"]["parts"][0]["text"] == "s"


def test_agents_disabled_env_hides_agent(monkeypatch):
    import importlib
    monkeypatch.setenv("AGENTS_DISABLED", "gemini, x")
    mod = importlib.reload(relay)
    try:
        assert mod.agent_enabled("gemini") is False
        assert mod.agent_enabled("grokbot") is True
    finally:
        monkeypatch.delenv("AGENTS_DISABLED")
        importlib.reload(relay)

"""[2단계 비서실장 2026-12-14] 클로드 메인이 회의 열기·결론 읽기·일 배정 (클로드 작성)."""
import json

from app import main as relay
from tests.test_meetings_20261214 import H, answer, client, env, owner, pend, woken  # noqa: F401

C = "/api/muse-chat/chief"


def test_only_chief_key_or_login_can_use_chief_api(client, owner):
    assert client.get(f"{C}/inbox").status_code == 401
    for src in ("web", "pickle", "grokbot"):
        assert client.get(f"{C}/inbox", headers=H[src]).status_code == 403
        assert client.post(f"{C}/send", json={"to": "pickle", "message": "x"}, headers=H[src]).status_code == 403
    assert client.get(f"{C}/inbox", headers=H["claude"]).status_code == 200
    assert client.get(f"{C}/inbox", headers=owner).status_code == 200


def test_chief_opens_meeting_marked_not_jason_approval(client, owner):
    res = client.post(f"{C}/meetings", json={"topic": "주간 일정 점검", "participants": ["web", "pickle"], "max_turns": 2},
                      headers=H["claude"])
    assert res.status_code == 200, res.text
    m = res.json()["meeting"]
    assert m["opened_by"] == "chief" and m["chief_acked"] is False
    assert m["utterances"][0]["speaker"] == "chief" and m["utterances"][0]["kind"] == "chief"
    msg = pend(client, "web")[0]["message"]
    assert "비서실장" in msg and "제이슨 승인 아님" in msg and "- 비서실장: 주간 일정 점검" in msg
    # 제이슨 화면(로그인)에서도 같은 회의가 보인다
    assert client.get(f"/api/meetings/{m['id']}", headers=owner).json()["meeting"]["opened_by"] == "chief"


def test_chief_meeting_conclusion_lands_in_inbox_then_ack(client):
    m = client.post(f"{C}/meetings", json={"topic": "보고 양식", "participants": ["web", "pickle"], "max_turns": 2,
                                           "summarizer": "web"}, headers=H["claude"]).json()["meeting"]
    answer(client, "web", "표로 하자")
    answer(client, "pickle", "좋다")
    card = {"summary": "표 양식으로", "decided": ["표"], "held": [], "owners": {"양식": "뮤즈"}, "approval_needed": False}
    answer(client, "web", json.dumps(card, ensure_ascii=False))
    box = client.get(f"{C}/inbox", headers=H["claude"]).json()
    assert [x["id"] for x in box["meetings"]] == [m["id"]]
    assert box["meetings"][0]["conclusion"]["summary"] == "표 양식으로"
    assert client.post(f"{C}/ack", json={"meeting_ids": [m["id"]]}, headers=H["claude"]).json()["acked"] == 1
    assert client.get(f"{C}/inbox", headers=H["claude"]).json()["meetings"] == []


def test_jason_meetings_do_not_show_in_chief_inbox(client, owner):
    client.post("/api/meetings", json={"topic": "제이슨 회의", "participants": ["web", "pickle"], "max_turns": 2}, headers=owner)
    client.post(f"/api/meetings/{client.get('/api/meetings', headers=owner).json()['meetings'][0]['id']}/stop", headers=owner)
    box = client.get(f"{C}/inbox", headers=H["claude"]).json()
    assert box["meetings"] == [] and box["running_meetings"] == []


def test_chief_assigns_work_and_reads_reply(client):
    res = client.post(f"{C}/send", json={"to": "pickle", "message": "내일 일정 요약"}, headers=H["claude"])
    assert res.status_code == 200, res.text
    item = res.json()["item"]
    assert item["by"] == "chief" and item["message"].startswith(relay.CHIEF_TAG)
    assert client.get(f"{C}/inbox", headers=H["claude"]).json()["waiting_items"] == [item["id"]]
    answer(client, "pickle", "요약 끝")
    box = client.get(f"{C}/inbox", headers=H["claude"]).json()
    assert [i["reply"] for i in box["items"]] == ["요약 끝"]
    assert client.get(f"{C}/items?ids={item['id']}", headers=H["claude"]).json()["items"][0]["status"] == "done"
    client.post(f"{C}/ack", json={"item_ids": [item["id"]]}, headers=H["claude"])
    assert client.get(f"{C}/inbox", headers=H["claude"]).json()["items"] == []


def test_chief_can_wake_grokbot_but_not_itself(client, woken):
    assert client.post(f"{C}/send", json={"to": "grokbot", "message": "현황 확인"}, headers=H["claude"]).status_code == 200
    assert [c[0] for c in woken] == ["grokbot"]
    assert client.post(f"{C}/send", json={"to": "claude", "message": "x"}, headers=H["claude"]).status_code == 422
    assert client.post(f"{C}/send", json={"to": "nobody", "message": "x"}, headers=H["claude"]).status_code == 422
    # 일반 send 로는 여전히 그록봇에게 못 보낸다
    assert client.post("/api/muse-chat/send", json={"message": "x", "source": "grokbot"}, headers=H["claude"]).status_code == 403


def test_chief_send_rate_limited(client, monkeypatch):
    monkeypatch.setattr(relay, "CHIEF_SEND_PER_HOUR", 2)
    codes = [client.post(f"{C}/send", json={"to": "pickle", "message": f"일 {n}"}, headers=H["claude"]).status_code
             for n in range(3)]
    assert codes == [200, 200, 429]


def test_chief_say_mention_hands_turn_over(client):
    m = client.post(f"{C}/meetings", json={"topic": "점검", "participants": ["web", "pickle", "agy"], "max_turns": 6},
                    headers=H["claude"]).json()["meeting"]
    assert m["current_speaker"] == "web"
    v = client.post(f"{C}/meetings/{m['id']}/say", json={"text": "@피클 먼저 봐줘"}, headers=H["claude"]).json()["meeting"]
    assert v["current_speaker"] == "pickle"
    kinds = [(u["speaker"], u["kind"]) for u in v["utterances"]]
    assert ("chief", "chief") in kinds[1:]
    assert any("비서실장 지목" in u["text"] for u in v["utterances"] if u["kind"] == "handoff")
    ended = client.post(f"{C}/meetings/{m['id']}/stop", headers=H["claude"]).json()["meeting"]
    assert ended["status"] == "ended" and ended["ended_reason"] == "stopped_by_chief"


def test_trigger_and_webhook_mark_chief_items(monkeypatch):
    sent = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: sent.append(req.data) or Resp())
    monkeypatch.setenv("CLAUDE_TRIGGER_URL", "https://claude.example.test/fire")
    monkeypatch.setenv("CLAUDE_TRIGGER_TOKEN", "t")
    monkeypatch.setenv("GROKBOT_WEBHOOK_URL", "https://grok.example.test/hook")
    monkeypatch.setenv("GROKBOT_WEBHOOK_SECRET", "s")
    item = relay.new_item("할 일", "claude")
    item["by"] = "chief"
    assert relay.post_agent_trigger(item)
    text = json.loads(sent[-1])["text"]
    assert "비서실장(클로드 메인)이 배정한 일" in text and "제이슨 승인이 아닙니다" in text
    g = relay.new_item("할 일", "grokbot")
    g["by"] = "chief"
    assert relay.post_agent_webhook(g)
    assert json.loads(sent[-1])["by"] == "chief"


def test_grokbot_daily_limit_from_chief(client, woken, monkeypatch, owner):
    """[제이슨 결정 B3] 비서실장 → 그록봇 배정은 하루 5건(환경변수로 조정). 제이슨 로그인 전송은 제한 없음."""
    monkeypatch.setenv("CHIEF_GROKBOT_PER_DAY", "2")
    codes = [client.post(f"{C}/send", json={"to": "grokbot", "message": f"일 {n}"}, headers=H["claude"]).status_code
             for n in range(3)]
    assert codes == [200, 200, 429]
    assert len(woken) == 2
    # 다른 비서는 하루 제한이 없다
    assert client.post(f"{C}/send", json={"to": "pickle", "message": "x"}, headers=H["claude"]).status_code == 200
    assert client.post("/api/muse-chat/send", json={"message": "직접", "source": "grokbot"}, headers=owner).status_code == 200
    monkeypatch.delenv("CHIEF_GROKBOT_PER_DAY")
    assert relay.chief_daily_limit("grokbot") == 5 and relay.chief_daily_limit("pickle") is None

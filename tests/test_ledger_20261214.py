"""[3단계 2026-12-14] 업무 대장 시험 (클로드 작성). TEST_PG_DSN 이 있으면 Postgres 저장소도 시험한다."""
import os

import pytest
from fastapi.testclient import TestClient

from app import ledger as L
from app import main as relay
from tests.test_meetings_20261214 import H, answer, client, env, owner, pend, woken  # noqa: F401

LG = "/api/muse-chat/ledger"


@pytest.fixture(autouse=True)
def no_db(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LEDGER_DATABASE_URL", raising=False)


def make(client, hdr, **kw):
    res = client.post(LG, json={"title": "주간 일정표 만들기", **kw}, headers=hdr)
    assert res.status_code == 200, res.text
    return res.json()["task"]


def test_create_numbers_by_kst_day_and_lists_open(client, owner):
    a = make(client, H["claude"], owner="agy", due="2026-12-20")
    b = make(client, owner, title="골프 일정 확인")
    day = L.kst_today()
    assert a["id"] == f"T-{day}-01" and b["id"] == f"T-{day}-02"
    assert a["created_by"] == "chief" and b["created_by"] == "jason" and a["status"] == "todo"
    body = client.get(LG, headers=owner).json()
    assert [t["id"] for t in body["tasks"]] == [b["id"], a["id"]] and body["counts"]["todo"] == 2 and body["store"] == "file"


def test_only_chief_or_login(client):
    for src in ("web", "pickle", "grokbot"):
        assert client.post(LG, json={"title": "x"}, headers=H[src]).status_code == 403
        assert client.get(LG, headers=H[src]).status_code == 403
    assert client.get(LG).status_code == 401


def test_grokbot_can_read_summary_only(client):
    make(client, H["claude"], owner="chief", approval="메일 발송")
    res = client.get(f"{LG}/summary", headers=H["grokbot"])
    assert res.status_code == 200
    text = res.json()["text"]
    assert "업무 대장 요약" in text and "■ 대기 1" in text and "승인 필요: 메일 발송" in text and "담당 비서실장" in text
    assert client.get(f"{LG}/summary", headers=H["web"]).status_code == 403


def test_sensitive_numbers_refused(client):
    assert client.post(LG, json={"title": "이체 110-123-456789 확인"}, headers=H["claude"]).status_code == 422
    t = make(client, H["claude"])
    assert client.post(f"{LG}/{t['id']}/update", json={"evidence": "카드 1234567890123"}, headers=H["claude"]).status_code == 422


def test_chief_needs_evidence_before_done_jason_does_not(client, owner):
    t = make(client, H["claude"])
    url = f"{LG}/{t['id']}/update"
    assert client.post(url, json={"status": "done"}, headers=H["claude"]).status_code == 409
    r = client.post(url, json={"evidence": "드라이브 파일 열어 내용 확인", "status": "done"}, headers=H["claude"]).json()["task"]
    assert r["status"] == "done" and r["evidence"][0]["by"] == "chief"
    assert [h["field"] for h in r["history"]] == ["created", "evidence", "status"]
    t2 = make(client, owner)
    assert client.post(f"{LG}/{t2['id']}/update", json={"status": "done"}, headers=owner).json()["task"]["status"] == "done"
    # 끝난 일은 기본 목록(open)에서 빠진다
    assert client.get(LG, headers=owner).json()["count"] == 0
    assert client.get(f"{LG}?status=all", headers=owner).json()["count"] == 2


def test_assignment_links_task_and_reply_moves_to_checking(client):
    t = make(client, H["claude"])
    item = client.post("/api/muse-chat/chief/send", json={"to": "pickle", "message": "요약해 줘", "task_id": t["id"]},
                       headers=H["claude"]).json()["item"]
    assert item["task_id"] == t["id"]
    got = client.get(f"{LG}/{t['id']}", headers=H["claude"]).json()["task"]
    assert got["status"] == "doing" and got["owner"] == "pickle" and got["links"]["item_ids"] == [item["id"]]
    answer(client, "pickle", "요약 끝")
    got = client.get(f"{LG}/{t['id']}", headers=H["claude"]).json()["task"]
    assert got["status"] == "checking"  # 완료는 비서실장이 확인한 뒤에만
    assert got["history"][-1]["by"] == "relay"
    assert client.post("/api/muse-chat/chief/send", json={"to": "pickle", "message": "x", "task_id": "T-nope"},
                       headers=H["claude"]).status_code == 404


def test_meeting_link_moves_to_checking_when_ended(client, owner):
    t = make(client, owner)
    m = client.post("/api/meetings", json={"topic": "양식", "participants": ["web", "pickle"], "max_turns": 2,
                                           "task_id": t["id"]}, headers=owner).json()["meeting"]
    assert client.get(f"{LG}/{t['id']}", headers=owner).json()["task"]["links"]["meeting_ids"] == [m["id"]]
    client.post(f"/api/meetings/{m['id']}/stop", headers=owner)
    assert client.get(f"{LG}/{t['id']}", headers=owner).json()["task"]["status"] == "checking"


def test_summary_text_groups_and_hides_old_done():
    t1 = L.new_task("T-1", "가", "", "agy", None, None, "chief")
    t2 = L.new_task("T-2", "나", "", None, "2026-12-20", None, "jason")
    t2["status"] = "checking"
    t3 = L.new_task("T-3", "옛날 일", "", None, None, None, "jason")
    t3["status"], t3["updated_at"] = "done", "2020-01-01T00:00:00+00:00"
    text = L.summary_text([t1, t2, t3])
    assert text.index("확인 중") < text.index("대기") and "옛날 일" not in text and "기한 2026-12-20" in text


@pytest.mark.skipif(not os.environ.get("TEST_PG_DSN"), reason="TEST_PG_DSN 없음")
def test_postgres_store_roundtrip():
    import psycopg

    dsn = os.environ["TEST_PG_DSN"]
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS ledger_tasks")
    pg = L.PgLedger(dsn)
    a = pg.create(lambda tid: L.new_task(tid, "가", "", None, None, None, "chief"))
    b = pg.create(lambda tid: L.new_task(tid, "나", "", None, None, None, "jason"))
    assert a["id"].endswith("-01") and b["id"].endswith("-02")
    a["status"] = "doing"
    pg.put(a)
    assert pg.get(a["id"])["status"] == "doing" and [t["id"] for t in pg.all()] == [a["id"], b["id"]]
    assert pg.get("T-none") is None

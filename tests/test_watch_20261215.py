"""[상시 점검 2026-12-15] 사무실2·집방 점검 시험 (클로드 작성)."""
from datetime import datetime, timedelta, timezone

import pytest

from app import main as relay
from app import watch as W
from tests.test_meetings_20261214 import H, client, env, owner, pend  # noqa: F401

HOME, OFF2 = "watch-home-key-0123456789", "watch-office2-key-0123456789"
WH = {"home": {"X-API-Key": HOME}, "office2": {"X-API-Key": OFF2}}
CHK = "/api/muse-chat/watch/check"
LG = "/api/muse-chat/ledger"


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("WATCH_HOME_API_KEY", HOME)
    monkeypatch.setenv("WATCH_OFFICE2_API_KEY", OFF2)
    monkeypatch.setenv("AGY_API_KEY", "agy-key-0123456789")


class Clock:
    def __init__(self, monkeypatch):
        self.t = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(relay, "now_iso", lambda: self.t.isoformat(timespec="milliseconds"))
        real = W.evaluate
        monkeypatch.setattr(W, "evaluate", lambda *a, **k: real(*a, now=self.t))

    def add(self, minutes):
        self.t += timedelta(minutes=minutes)


def watch_tasks(client, owner, status="all"):
    return [t for t in client.get(f"{LG}?status={status}", headers=owner).json()["tasks"] if t.get("watch")]


def test_watch_key_only_reaches_check(client, owner):
    assert client.post(CHK, headers=WH["home"]).status_code == 200
    assert client.post(CHK, headers=H["claude"]).status_code == 403
    assert client.post(CHK).status_code == 401
    for path in (LG, "/api/muse-chat/chief/inbox", "/api/muse-chat/pending?source=web"):
        assert client.get(path, headers=WH["home"]).status_code in (403,), path
    assert client.post("/api/muse-chat/send", json={"message": "x", "source": "web"}, headers=WH["home"]).status_code == 403


def test_unknown_after_restart_is_not_down(client, owner):
    r = client.post(CHK, headers=WH["office2"]).json()
    assert r["states"]["host:office2"] == "up" and r["states"]["host:home"] == "unknown"
    assert r["states"]["agent:agy"] == "unknown" and r["changes"] == []
    assert watch_tasks(client, owner) == []


def test_home_down_once_then_recovers(client, owner, monkeypatch):
    clk = Clock(monkeypatch)
    client.post(CHK, headers=WH["home"])
    client.post(CHK, headers=WH["office2"])
    for _ in range(3):  # 집방이 30분 신호 없음 — 아직 끊김 아님
        clk.add(10)
        assert client.post(CHK, headers=WH["office2"]).json()["changes"] == []
    clk.add(10)  # 40분 → 끊김 1건
    r = client.post(CHK, headers=WH["office2"]).json()
    assert [c["change"] for c in r["changes"]] == ["down"]
    for _ in range(3):  # 계속 끊겨도 기록은 한 건뿐
        clk.add(10)
        assert client.post(CHK, headers=WH["office2"]).json()["changes"] == []
    open_ = watch_tasks(client, owner, "open")
    assert len(open_) == 1 and open_[0]["title"] == "[점검] 집방 PC 끊김" and open_[0]["created_by"] == "watch"
    clk.add(1)
    r = client.post(CHK, headers=WH["home"]).json()  # 집방이 돌아옴
    assert [c["change"] for c in r["changes"]] == ["up"]
    done = watch_tasks(client, owner)
    assert done[0]["status"] == "done" and "확인 주체" in done[0]["evidence"][0]["text"]
    assert watch_tasks(client, owner, "open") == []


def test_agy_poll_stale_and_chief_item_delay(client, owner, monkeypatch):
    clk = Clock(monkeypatch)
    agy = {"X-API-Key": "agy-key-0123456789"}
    client.get("/api/muse-chat/pending", headers=agy)
    client.post("/api/muse-chat/chief/send", json={"to": "pickle", "message": "요약"}, headers=H["claude"])
    assert client.post(CHK, headers=WH["office2"]).json()["states"]["agent:agy"] == "up"
    clk.add(61)
    r = client.post(CHK, headers=WH["office2"]).json()
    assert sorted(c["target"] for c in r["changes"]) == ["agent:agy", "items:chief"]
    titles = sorted(t["title"] for t in watch_tasks(client, owner, "open"))
    assert titles == ["[점검] AGY 확인 프로그램 끊김", "[점검] 비서실장 배정 답 지연 끊김"]


def test_relay_outage_recorded_once_as_done(client, owner):
    r = client.post(CHK, json={"relay_fail_since": "2026-12-15T02:00:00+00:00", "relay_fail_count": 3}, headers=WH["home"]).json()
    assert [c["change"] for c in r["changes"]] == ["recorded"]
    t = watch_tasks(client, owner)[0]
    assert t["status"] == "done" and "집방에서 12/15 11:00부터 3회 실패" in t["request"]


def test_manual_close_lets_next_outage_reopen(client, owner, monkeypatch):
    clk = Clock(monkeypatch)
    client.post(CHK, headers=WH["home"])
    clk.add(40)
    tid = client.post(CHK, headers=WH["office2"]).json()["changes"][0]["task_id"]
    client.post(f"{LG}/{tid}/update", json={"status": "held"}, headers=owner)  # 보류도 열린 상태
    clk.add(10)
    assert client.post(CHK, headers=WH["office2"]).json()["changes"] == []
    client.post(f"{LG}/{tid}/update", json={"status": "done"}, headers=owner)  # 제이슨이 닫음
    clk.add(10)
    r = client.post(CHK, headers=WH["office2"]).json()
    assert [c["change"] for c in r["changes"]] == ["down"] and r["changes"][0]["task_id"] != tid


def test_status_for_chief(client):
    client.post(CHK, headers=WH["home"])
    body = client.get("/api/muse-chat/watch/status", headers=H["claude"]).json()
    assert body["states"]["host:home"]["state"] == "up"
    assert client.get("/api/muse-chat/watch/status", headers=WH["home"]).status_code == 403


def test_watch_key_by_sha256_fingerprint(client, monkeypatch):
    import hashlib

    monkeypatch.delenv("WATCH_OFFICE2_API_KEY")
    monkeypatch.setenv("WATCH_OFFICE2_KEY_SHA256", hashlib.sha256(OFF2.encode()).hexdigest().upper())
    assert client.post(CHK, headers=WH["office2"]).json()["host"] == "office2"
    assert client.post(CHK, headers={"X-API-Key": "wrong-key-0123456789"}).status_code == 401

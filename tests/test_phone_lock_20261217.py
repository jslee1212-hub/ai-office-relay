"""[폰 잠금 2026-12-17] 폴드6 잠금 시험 (클로드 작성)."""
from datetime import datetime, timedelta, timezone

import pytest

from app import main as relay
from tests.test_meetings_20261214 import H, client, env, owner, pend  # noqa: F401

HOME = "watch-home-key-0123456789"
WH = {"X-API-Key": HOME}
LK, UL = "/api/muse-chat/phone/lock", "/api/muse-chat/phone/unlock"


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("WATCH_HOME_API_KEY", HOME)


class Clock:
    def __init__(self, monkeypatch, hour_kst=10):
        self.t = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc) + timedelta(hours=hour_kst - 9)
        monkeypatch.setattr(relay, "now_iso", lambda: self.t.isoformat(timespec="milliseconds"))

    def add(self, sec):
        self.t += timedelta(seconds=sec)


def test_lock_busy_unlock(client, monkeypatch):
    Clock(monkeypatch)
    r = client.post(LK, json={"purpose": "버드 질문", "ttl_sec": 60}, headers=WH)
    assert r.status_code == 200 and r.json()["lock"]["owner"] == "watch:home"
    again = client.post(LK, json={"ttl_sec": 60}, headers=WH)  # 같은 주인은 연장
    assert again.status_code == 200
    other = client.post(LK, json={}, headers=H["claude"])
    assert other.status_code == 409 and other.json()["reason"] == "busy"
    assert client.post(UL, json={}, headers=H["claude"]).status_code == 409  # 남의 잠금은 못 푼다
    assert client.get(LK, headers=H["claude"]).json()["lock"]["owner"] == "watch:home"
    assert client.post(UL, json={}, headers=WH).json()["released"] is True
    assert client.post(LK, json={}, headers=H["claude"]).status_code == 200


def test_lock_expires(client, monkeypatch):
    clk = Clock(monkeypatch)
    client.post(LK, json={"ttl_sec": 30}, headers=WH)
    clk.add(31)
    assert client.get(LK, headers=WH).json()["lock"] is None
    assert client.post(LK, json={}, headers=H["claude"]).status_code == 200


def test_no_grokbot_hours_and_auth(client, monkeypatch):
    # 12/17 제이슨 결정: 07~09시 그록봇 전용 시간 없앰 — 잠금 순서만 지킴
    Clock(monkeypatch, hour_kst=8)
    r = client.post(LK, json={}, headers=WH)
    assert r.status_code == 200
    assert client.post(LK, json={}).status_code == 401
    assert client.post(LK, json={"phone": "flip"}, headers=H["claude"]).status_code == 404
    assert client.post(LK, json={"ttl_sec": 9999}, headers=H["claude"]).status_code == 422


def test_fold8_lock_separate(client, monkeypatch):
    Clock(monkeypatch, hour_kst=10)
    assert client.post(LK, json={"phone": "fold8"}, headers=H["claude"]).status_code == 200
    assert client.post(LK, json={}, headers=WH).status_code == 200  # 폴드6은 따로
    assert client.post(LK, json={"phone": "fold8"}, headers=WH).status_code == 409

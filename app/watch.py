"""[상시 점검 2026-12-15] 사무실2·집방이 10분마다 부르는 점검(AI 를 부르지 않음, 그록봇 의견 반영).

- 두 PC 는 /api/muse-chat/watch/check 를 부르기만 한다(부른 것 자체가 '살아 있음' 신호). 판단은 여기서 한다.
- 서로를 본다: 사무실2 신호가 끊기면 집방 점검 때, 집방 신호가 끊기면 사무실2 점검 때 드러난다.
- 업무 대장에는 상태가 바뀔 때만 적는다(끊김 → 일 1건 열기, 복구 → 그 일 닫기). 같은 끊김은 한 건뿐.
- DB(Neon)는 바뀔 때만 건드린다(10분마다 DB 를 깨우면 무료 사용량을 넘긴다). 열린 점검 일은 메모리에 둔다.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

HOSTS = {"home": "집방", "office2": "사무실2"}  # 늘 켜 두는 PC — 신호가 끊기면 '끊김'
# [로그인 만료 2026-12-15] 늘 켜 두지 않는 PC 는 로그인 만료만 알린다(끊김 판단 안 함).
LOGIN_ONLY_HOSTS = {"office": "사무실", "living": "거실"}
ALL_HOSTS = {**HOSTS, **LOGIN_ONLY_HOSTS}


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else default


def host_stale_sec() -> int:
    return _int_env("WATCH_HOST_STALE_SEC", 35 * 60)  # 10분 점검 3번 빠지면 끊김


def agent_stale_sec() -> int:
    return _int_env("WATCH_AGENT_STALE_SEC", 15 * 60)  # AGY 는 1분마다 확인하므로 15분이면 멈춤


def item_stale_sec() -> int:
    return _int_env("WATCH_ITEM_STALE_SEC", 60 * 60)  # 비서실장 배정이 1시간 넘게 답이 없으면


def login_warn_sec() -> int:
    return _int_env("WATCH_LOGIN_WARN_DAYS", 7) * 86400  # Claude 로그인 만료 7일 전부터 알림


def watch_key_env(host: str) -> str:
    return f"WATCH_{host.upper()}_API_KEY"


def age(iso: Optional[str], now: datetime) -> Optional[float]:
    if not iso:
        return None
    try:
        return (now - datetime.fromisoformat(iso)).total_seconds()
    except ValueError:
        return None


def _kst(dt: datetime) -> str:
    return dt.astimezone(timezone(timedelta(hours=9))).strftime("%m/%d %H:%M")


def evaluate(beats: dict[str, str], polls: dict[str, str], items: list[dict[str, Any]],
             watched_agents: list[str], now: Optional[datetime] = None,
             logins: Optional[dict[str, str]] = None) -> dict[str, dict[str, Any]]:
    """대상별 상태: up / down / unknown(릴레이가 다시 켜진 뒤 아직 신호를 못 받음 — 끊김으로 보지 않는다)."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, dict[str, Any]] = {}
    for host, label in HOSTS.items():
        a = age(beats.get(host), now)
        state = "unknown" if a is None else ("down" if a > host_stale_sec() else "up")
        out[f"host:{host}"] = {"label": f"{label} PC", "state": state, "last": beats.get(host)}
    for aid in watched_agents:
        a = age(polls.get(aid), now)
        state = "unknown" if a is None else ("down" if a > agent_stale_sec() else "up")
        out[f"agent:{aid}"] = {"label": f"{aid.upper()} 확인 프로그램", "state": state, "last": polls.get(aid)}
    stalled = [i for i in items if i.get("by") == "chief" and i.get("status") == "pending"
               and (age(i.get("created_at"), now) or 0) > item_stale_sec()]
    out["items:chief"] = {
        "label": "비서실장 배정 답 지연",
        "state": "down" if stalled else "up",
        "last": None,
        "detail": ", ".join(f"{i['source']}({i['id'][:8]})" for i in stalled[:10]),
    }
    for host, iso in sorted((logins or {}).items()):
        try:
            exp = datetime.fromisoformat(iso)
            left = (exp - now).total_seconds()
        except (ValueError, TypeError):
            continue
        label = ALL_HOSTS.get(host, host)
        out[f"login:{host}"] = {
            "label": f"{label} Claude 로그인",
            "state": "down" if left < login_warn_sec() else "up",
            "last": iso,
            "title": f"[점검] {label} Claude 로그인 만료 {'지남' if left < 0 else '임박'}({_kst(exp)[:5]})",
            "detail": f"만료 {_kst(exp)} KST · 할 일: {label} PC PowerShell 에서 claude auth login",
            "ok": f"로그인 갱신됨(새 만료 {_kst(exp)} KST)",
        }
    return out

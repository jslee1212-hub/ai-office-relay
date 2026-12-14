"""[3단계 2026-12-14] 업무 대장: 누가 무엇을 맡았고 어디까지 됐는지 한 곳에 남긴다(제이슨 결정 A3).

- 원본은 릴레이 DB(Neon Postgres, DATABASE_URL). DB 주소가 없으면(로컬·시험) JSON 파일에 둔다.
- 사랑방 현황판은 그록봇 담당 그대로. 릴레이는 요약 글(/ledger/summary)만 내주고, 반영은 그록봇이 한다.
- '완료'는 확인한 근거가 있을 때만(비서실장 키는 근거 없이 완료로 못 바꾼다). 결정·승인은 제이슨만.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

log = logging.getLogger("ai_office_relay")
KST = timezone(timedelta(hours=9))

STATUSES = ("todo", "doing", "checking", "done", "failed", "held")
STATUS_KO = {"todo": "대기", "doing": "진행", "checking": "확인 중", "done": "완료", "failed": "실패", "held": "보류"}
OPEN_STATUSES = ("todo", "doing", "checking", "held")
MAX_EVIDENCE = 50
MAX_HISTORY = 100
MAX_LINKS = 50
# 계좌번호처럼 보이는 숫자 묶음·긴 숫자열은 대장에 넣지 않는다(외부 AI 에게도 보이는 자리라서).
SENSITIVE_RE = re.compile(r"\d{2,6}-\d{2,6}-\d{2,8}|\d{10,}")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def kst_today() -> str:
    return datetime.now(KST).strftime("%Y%m%d")


def looks_sensitive(*texts: Optional[str]) -> bool:
    return any(t and SENSITIVE_RE.search(t) for t in texts)


def new_task(task_id: str, title: str, request: str, owner: Optional[str], due: Optional[str],
             approval: Optional[str], by: str) -> dict[str, Any]:
    at = now_iso()
    return {
        "id": task_id,
        "title": title,
        "request": request,
        "owner": owner,
        "status": "todo",
        "due": due,
        "approval": approval,
        "evidence": [],
        "links": {"item_ids": [], "meeting_ids": []},
        "created_by": by,
        "created_at": at,
        "updated_at": at,
        "history": [{"at": at, "by": by, "field": "created", "from": None, "to": "todo"}],
    }


def record(task: dict[str, Any], by: str, field: str, old: Any, new: Any) -> None:
    task.setdefault("history", []).append({"at": now_iso(), "by": by, "field": field, "from": old, "to": new})
    task["history"] = task["history"][-MAX_HISTORY:]
    task["updated_at"] = now_iso()


def summary_text(tasks: list[dict[str, Any]], done_days: int = 7, label: Any = None) -> str:
    """현황판에 옮길 요약(그록봇이 읽어 반영). 금액·계좌 등은 대장에 애초에 넣지 않는다."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=done_days)).isoformat()
    lines = [f"[업무 대장 요약 · {datetime.now(KST).strftime('%m/%d %H:%M')} KST · 원본: 릴레이 DB]"]
    order = ("checking", "doing", "todo", "held", "failed", "done")
    for st in order:
        group = [t for t in tasks if t["status"] == st and (st not in ("done", "failed") or t["updated_at"] >= cutoff)]
        if not group:
            continue
        lines.append(f"■ {STATUS_KO[st]} {len(group)}")
        for t in sorted(group, key=lambda x: x["created_at"]):
            extra = []
            if t.get("owner"):
                extra.append(f"담당 {label(t['owner']) if label else t['owner']}")
            if t.get("due"):
                extra.append(f"기한 {t['due']}")
            if t.get("approval"):
                extra.append(f"승인 필요: {t['approval']}")
            lines.append(f"- {t['id']} {t['title']}" + (f" ({', '.join(extra)})" if extra else ""))
    if len(lines) == 1:
        lines.append("- 진행 중인 일 없음")
    return "\n".join(lines)


class FileLedger:
    """DB 주소가 없을 때(시험·로컬). Render 무료 디스크는 재시작 때 지워지므로 운영에서는 DB 를 쓴다."""

    kind = "file"

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _load(self) -> list[dict[str, Any]]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else []
        except FileNotFoundError:
            return []

    def _save(self, tasks: list[dict[str, Any]]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(tasks, fh, ensure_ascii=False)
        os.replace(tmp, self.path)

    def all(self) -> list[dict[str, Any]]:
        with self.lock:
            return sorted(self._load(), key=lambda t: t["created_at"])

    def get(self, task_id: str) -> Optional[dict[str, Any]]:
        with self.lock:
            return next((t for t in self._load() if t["id"] == task_id), None)

    def create(self, make: Any) -> dict[str, Any]:
        """make(task_id) → task. 번호는 'T-YYYYMMDD-NN'(KST 날짜별 일련번호)."""
        with self.lock:
            tasks = self._load()
            task = make(next_id(kst_today(), [t["id"] for t in tasks]))
            tasks.append(task)
            self._save(tasks)
            return task

    def put(self, task: dict[str, Any]) -> None:
        with self.lock:
            tasks = [t for t in self._load() if t["id"] != task["id"]] + [task]
            self._save(tasks)


def next_id(day: str, existing: list[str]) -> str:
    prefix = f"T-{day}-"
    nums = [int(x[len(prefix):]) for x in existing if x.startswith(prefix) and x[len(prefix):].isdigit()]
    return f"{prefix}{(max(nums) + 1) if nums else 1:02d}"


class PgLedger:
    """Neon Postgres. 표 하나(ledger_tasks)에 일 하나를 JSON 으로 둔다(양이 적어 단순하게)."""

    kind = "postgres"
    DDL = (
        "CREATE TABLE IF NOT EXISTS ledger_tasks ("
        " id text PRIMARY KEY, status text NOT NULL, data jsonb NOT NULL,"
        " created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL)"
    )

    def __init__(self, dsn: str) -> None:
        import psycopg  # noqa: F401  (없으면 여기서 실패 → 파일로 대체)

        self.dsn = dsn
        self.ready = False
        self.lock = threading.Lock()

    def _conn(self) -> Any:
        import psycopg

        conn = psycopg.connect(self.dsn, connect_timeout=15, autocommit=True)
        if not self.ready:
            conn.execute(self.DDL)
            self.ready = True
        return conn

    def all(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT data FROM ledger_tasks ORDER BY created_at").fetchall()
        return [r[0] for r in rows]

    def get(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT data FROM ledger_tasks WHERE id = %s", (task_id,)).fetchone()
        return row[0] if row else None

    def create(self, make: Any) -> dict[str, Any]:
        from psycopg.types.json import Jsonb

        day = kst_today()
        with self.lock, self._conn() as conn:
            for _ in range(5):
                ids = [r[0] for r in conn.execute("SELECT id FROM ledger_tasks WHERE id LIKE %s", (f"T-{day}-%",))]
                task = make(next_id(day, ids))
                cur = conn.execute(
                    "INSERT INTO ledger_tasks (id, status, data, created_at, updated_at) VALUES (%s, %s, %s, %s, %s)"
                    " ON CONFLICT (id) DO NOTHING",
                    (task["id"], task["status"], Jsonb(task), task["created_at"], task["updated_at"]),
                )
                if cur.rowcount == 1:
                    return task
        raise RuntimeError("could not allocate task id")

    def put(self, task: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb

        with self._conn() as conn:
            conn.execute(
                "INSERT INTO ledger_tasks (id, status, data, created_at, updated_at) VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, data = EXCLUDED.data,"
                " updated_at = EXCLUDED.updated_at",
                (task["id"], task["status"], Jsonb(task), task["created_at"], task["updated_at"]),
            )


def make_ledger(file_path: str) -> Any:
    dsn = os.environ.get("LEDGER_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if dsn.strip():
        try:
            return PgLedger(dsn.strip())
        except Exception as exc:  # psycopg 가 없으면 파일로(로그만)
            log.error("ledger: postgres unavailable, using file: %s", type(exc).__name__)
    return FileLedger(file_path)

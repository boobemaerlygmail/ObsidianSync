from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

PIPE = chr(124)
BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "handoff" / "obsidian_memory.sqlite"
TASK_ID_NUM_RE = re.compile(r"^t(\d+)$", flags=re.IGNORECASE)


def get_conn(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


@contextmanager
def connect_db(db_path: Path = DB_PATH) -> Iterator[sqlite3.Connection]:
    conn = get_conn(db_path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(db_path: Path = DB_PATH) -> None:
    with connect_db(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                defer_count INTEGER NOT NULL DEFAULT 0,
                source_file TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS outbox_events (
                event_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_error TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details_json TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
                rel_path UNINDEXED,
                stem,
                content,
                tokenize='unicode61'
            );
            """
        )
        existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        migrations = [
            ("norm_key", "TEXT DEFAULT ''"),
            ("first_seen_date", "TEXT DEFAULT ''"),
            ("last_seen_date", "TEXT DEFAULT ''"),
            ("horizon", "TEXT DEFAULT 'day'"),
            ("reason_tag", "TEXT DEFAULT ''"),
            ("seen_dates_json", "TEXT DEFAULT '[]'"),
        ]
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def};")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_norm_key ON tasks(norm_key);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);")


def log_audit(event_type: str, details: dict, db_path: Path = DB_PATH) -> None:
    with connect_db(db_path) as conn:
        conn.execute(
            "INSERT INTO audit_log (ts, event_type, details_json) VALUES (?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), event_type, json.dumps(details, ensure_ascii=False)),
        )


def enqueue_outbox(payload: dict, db_path: Path = DB_PATH) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    eid = hashlib.sha256(f"{datetime.now().isoformat()}{PIPE}{raw}".encode("utf-8")).hexdigest()[:16]
    with connect_db(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO outbox_events (event_id, payload_json, status, created_at) VALUES (?, ?, 'pending', ?)",
            (eid, raw, datetime.now().isoformat(timespec="seconds")),
        )
    return eid


def upsert_task(
    task_id: str,
    title: str,
    status: str = "open",
    defer_delta: int = 0,
    source_file: str = "",
    db_path: Path = DB_PATH,
) -> int:
    now_s = datetime.now().isoformat(timespec="seconds")
    with connect_db(db_path) as conn:
        row = conn.execute("SELECT defer_count FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        new_defer = (int(row["defer_count"]) + defer_delta) if row else max(0, defer_delta)
        conn.execute(
            """
            INSERT INTO tasks (task_id, title, status, defer_count, source_file, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                title = excluded.title,
                status = excluded.status,
                defer_count = excluded.defer_count,
                source_file = excluded.source_file,
                updated_at = excluded.updated_at
            """,
            (task_id, title.strip(), status, new_defer, source_file, now_s),
        )
        return new_defer


def allocate_task_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta_kv WHERE key = 'next_task_seq'").fetchone()
    next_seq = int(row["value"]) if (row and str(row["value"]).isdigit()) else 101

    max_existing = 100
    for r in conn.execute("SELECT task_id FROM tasks").fetchall():
        m = TASK_ID_NUM_RE.match(str(r["task_id"] or "").strip())
        if m:
            max_existing = max(max_existing, int(m.group(1)))

    eff_seq = max(next_seq, max_existing + 1)
    conn.execute(
        "INSERT INTO meta_kv (key, value) VALUES ('next_task_seq', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(eff_seq + 1),),
    )
    return f"t{eff_seq}"


def upsert_task_ssot(
    conn: sqlite3.Connection,
    title: str,
    norm_key: str,
    status: str,
    obs_date_iso: str,
    source_file: str,
    horizon: str = "day",
    explicit_id: Optional[str] = None,
    reason_tag: str = "",
) -> dict[str, Any]:
    now_s = datetime.now().isoformat(timespec="seconds")
    existing = None
    if explicit_id:
        existing = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (explicit_id,)).fetchone()
    if existing is None and norm_key and len(norm_key) >= 10:
        existing = conn.execute(
            "SELECT * FROM tasks WHERE norm_key = ? ORDER BY updated_at DESC LIMIT 1",
            (norm_key,),
        ).fetchone()

    if existing is None:
        tid = explicit_id or allocate_task_id(conn)
        seen_dates = [obs_date_iso] if (obs_date_iso and status == "open") else []
        defer_cnt = 0
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, title, status, defer_count, source_file, updated_at,
                norm_key, first_seen_date, last_seen_date, horizon, reason_tag, seen_dates_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                title.strip(),
                status,
                defer_cnt,
                source_file,
                now_s,
                norm_key,
                obs_date_iso,
                obs_date_iso,
                horizon,
                reason_tag,
                json.dumps(seen_dates, ensure_ascii=False),
            ),
        )
        return {
            "task_id": tid,
            "status": status,
            "defer_count": defer_cnt,
            "created": True,
        }

    tid = str(existing["task_id"])
    prev_status = str(existing["status"] or "open")
    prev_first = str(existing["first_seen_date"] or obs_date_iso)
    prev_last = str(existing["last_seen_date"] or obs_date_iso)
    prev_reason = str(existing["reason_tag"] or "")
    try:
        seen_list = list(json.loads(existing["seen_dates_json"] or "[]"))
    except Exception:
        seen_list = []

    if status == "open" and obs_date_iso and obs_date_iso not in seen_list:
        seen_list.append(obs_date_iso)
        seen_list.sort()

    if status in ("done", "cancelled"):
        final_status = status
    elif prev_status in ("done", "cancelled"):
        final_status = prev_status
    else:
        final_status = status

    defer_cnt = max(0, len(set(seen_list)) - 1)
    first_dt = min(prev_first, obs_date_iso) if (prev_first and obs_date_iso) else (prev_first or obs_date_iso)
    last_dt = max(prev_last, obs_date_iso) if (prev_last and obs_date_iso) else (prev_last or obs_date_iso)
    eff_title = title.strip() if len(title.strip()) >= len(str(existing["title"] or "")) else str(existing["title"])
    eff_reason = reason_tag or prev_reason

    conn.execute(
        """
        UPDATE tasks SET
            title = ?,
            status = ?,
            defer_count = ?,
            source_file = ?,
            updated_at = ?,
            norm_key = ?,
            first_seen_date = ?,
            last_seen_date = ?,
            horizon = ?,
            reason_tag = ?,
            seen_dates_json = ?
        WHERE task_id = ?
        """,
        (
            eff_title,
            final_status,
            defer_cnt,
            source_file or str(existing["source_file"] or ""),
            now_s,
            norm_key or str(existing["norm_key"] or ""),
            first_dt,
            last_dt,
            horizon or str(existing["horizon"] or "day"),
            eff_reason,
            json.dumps(sorted(set(seen_list)), ensure_ascii=False),
            tid,
        ),
    )
    return {
        "task_id": tid,
        "status": final_status,
        "defer_count": defer_cnt,
        "created": False,
    }


def get_kaizen_defer_alerts(threshold: int = 3, db_path: Path = DB_PATH) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect_db(db_path) as conn:
        rows = conn.execute(
            """
            SELECT task_id, title, status, defer_count, first_seen_date, last_seen_date, source_file, reason_tag
            FROM tasks
            WHERE status = 'open' AND defer_count >= ?
            ORDER BY defer_count DESC, last_seen_date DESC
            """,
            (int(threshold),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_tasks_summary(db_path: Path = DB_PATH) -> dict[str, Any]:
    init_db(db_path)
    with connect_db(db_path) as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status").fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        total = sum(counts.values())
        max_def_row = conn.execute("SELECT MAX(defer_count) AS m FROM tasks WHERE status = 'open'").fetchone()
        max_def = int(max_def_row["m"] or 0) if max_def_row else 0
    return {
        "total": total,
        "open": counts.get("open", 0),
        "done": counts.get("done", 0),
        "cancelled": counts.get("cancelled", 0),
        "max_open_defer": max_def,
    }


def index_vault_fts(vault_root: Path, db_path: Path = DB_PATH, max_files: int = 5000) -> int:
    if not vault_root.exists():
        return 0
    indexed = 0
    with connect_db(db_path) as conn:
        conn.execute("DELETE FROM vault_fts;")
        batch = []
        for md in vault_root.rglob("*.md"):
            if indexed >= max_files:
                break
            if any(part.startswith(".") for part in md.parts):
                continue
            try:
                text = md.read_text(encoding="utf-8-sig", errors="ignore")
            except OSError:
                continue
            rel = str(md.relative_to(vault_root)).replace("\\", "/")
            batch.append((rel, md.stem, text[:25000]))
            indexed += 1
            if len(batch) >= 200:
                conn.executemany("INSERT INTO vault_fts (rel_path, stem, content) VALUES (?, ?, ?)", batch)
                batch.clear()
        if batch:
            conn.executemany("INSERT INTO vault_fts (rel_path, stem, content) VALUES (?, ?, ?)", batch)
    log_audit("vault_fts_reindex", {"indexed_files": indexed}, db_path=db_path)
    return indexed


def search_offline(query: str, limit: int = 5, db_path: Path = DB_PATH) -> list[dict]:
    tokens = [t for t in query.strip().split() if len(t) >= 2]
    if not tokens:
        return []
    fts_q = " AND ".join(f'"{t.replace(chr(34), "")}"' for t in tokens[:6])
    with connect_db(db_path) as conn:
        rows = conn.execute(
            """
            SELECT rel_path, stem, snippet(vault_fts, 2, '[', ']', '...', 18) AS snip
            FROM vault_fts
            WHERE vault_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_q, limit),
        ).fetchall()
    return [dict(r) for r in rows]
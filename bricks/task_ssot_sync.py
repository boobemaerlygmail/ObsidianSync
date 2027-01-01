from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.local_db import (
    DB_PATH,
    connect_db,
    get_kaizen_defer_alerts,
    get_tasks_summary,
    init_db,
    log_audit,
    upsert_task_ssot,
)
from lego_core import atomic_write_text, backup_file

# ==============================================================================
# TASK_SSOT_SYNC v1.0 (Этап 2 - Двусторонняя синхронизация SQLite + ^tNNN, 0 PII)
# - Устойчивые Obsidian Block IDs (^t101, ^t102...) без визуального шума
# - Точный счётчик переносов Кайдзен по уникальным дням (иммунитет к PT2M)
# - Двусторонняя синхронизация статусов [x]/[-] между Днём, Неделей и SQLite
# - Архивные дни (до today) обрабатываются строго в режиме Read-Only (No-Loss)
# ==============================================================================

PIPE = chr(124)
BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
REPORT_PATH = HANDOFF_DIR / "task_ssot_report.md"
PROFILE_CORE_PATH = BASE_DIR / "config" / "profile_core.json"


def _alt(parts: list[str]) -> str:
    return "(?:" + PIPE.join(parts) + ")"


BLOCK_ID_RE = re.compile(r"(?:[ \t]+\^(t\d+)\.?)+$")
CHECKBOX_LINE_RE = re.compile(r"^([ \t]*-\s*)\[([ xX/\-])\]\s+(.+)$")
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
REASON_TAG_RE = re.compile(r"(#причина/[^\s,;)\]]+)", flags=re.IGNORECASE)
SRC_DATE_META_RE = re.compile(r"\s*\*?\(из\s+(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\)\*?", flags=re.IGNORECASE)
DONE_STAMP_RE = re.compile(r"\s*✅\s*\d{4}-\d{2}-\d{2}")

SKIP_SECTIONS_RE = re.compile(
    _alt([
        r"задачи\s+и\s+планы", r"план\s+дня\b", r"оптимальный\s+план\s+дня",
        r"главное\s+на\s+сегодня", r"дела\s+по\s+пути", r"узкое\s+место",
        r"корректировка\s+и\s+резервы", r"сводка\s+изменений",
        r"невыполненные\s+задачи", r"отложенные\s+задачи",
        r"каскад\s+целей", r"сквозная\s+проверка", r"уведомления\s+обработки",
    ]),
    flags=re.IGNORECASE,
)


def load_kaizen_defer_threshold() -> int:
    try:
        if PROFILE_CORE_PATH.exists():
            data = json.loads(PROFILE_CORE_PATH.read_text(encoding="utf-8-sig"))
            val = int((data.get("kaizen_limits") or {}).get("max_defer_count_before_5_why") or 3)
            return max(1, val)
    except Exception:
        pass
    return 3


def extract_block_id(line_body: str) -> Optional[str]:
    m = BLOCK_ID_RE.search(line_body or "")
    return m.group(1).lower() if m else None


def strip_block_id(text: str) -> str:
    return re.sub(r"[ \t]+\^t\d+\.?", "", text or "").rstrip()


def clean_task_title(raw_body: str) -> str:
    s = strip_block_id(raw_body)
    s = WIKILINK_RE.sub(lambda m: m.group(1).split(PIPE)[-1].strip(), s)
    s = SRC_DATE_META_RE.sub("", s)
    s = DONE_STAMP_RE.sub("", s)
    s = re.sub(r"[*_`~]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def make_task_norm_key(raw_body: str) -> str:
    from bricks.dedup_core import canonical_exact_key
    return canonical_exact_key(raw_body)[:64]


def _mark_to_status(mark: str) -> str:
    m = (mark or " ").lower()
    if m == "x":
        return "done"
    if m == "-":
        return "cancelled"
    return "open"


def _parse_top_level_tasks(raw_text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    in_code = False
    in_auto = False
    skip_sec = False

    for idx, ln in enumerate(raw_text.splitlines()):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if "<!-- OPERATOR_COACH_START -->" in st or "<!-- GOAL_CASCADE_START -->" in st:
            in_auto = True
            continue
        if "<!-- OPERATOR_COACH_END -->" in st or "<!-- GOAL_CASCADE_END -->" in st:
            in_auto = False
            continue
        if in_auto:
            continue
        if st.startswith("#"):
            skip_sec = bool(SKIP_SECTIONS_RE.search(st))
            continue
        if skip_sec:
            continue
        if ln.startswith(("\t", "  ")):
            continue
        m = CHECKBOX_LINE_RE.match(ln)
        if not m:
            continue
        mark = m.group(2)
        body = m.group(3).strip()
        title = clean_task_title(body)
        if len(title) < 6:
            continue
        rm = REASON_TAG_RE.search(body)
        items.append({
            "line_idx": idx,
            "prefix": m.group(1),
            "mark": mark,
            "status": _mark_to_status(mark),
            "raw_body": body,
            "title": title,
            "norm_key": make_task_norm_key(body),
            "block_id": extract_block_id(body),
            "reason_tag": rm.group(1) if rm else "",
        })
    return items


def _find_day_note(cfg: Any, vindex: Any, dt: date) -> Optional[Path]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = dt.strftime(fmt)
    if vindex is not None:
        dated = getattr(vindex, "dated_notes", {}) or {}
        p = dated.get(dt) or dated.get(d_str)
        if p and Path(p).exists():
            return Path(p)
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir:
        cand = Path(daily_dir) / f"{d_str}.md"
        if cand.exists():
            return cand
    return None


def _find_week_note(cfg: Any, vindex: Any, ref_day: date) -> Optional[Path]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    mon = ref_day - timedelta(days=ref_day.weekday())
    sun = mon + timedelta(days=6)
    w_stem = f"неделя с {mon.strftime(fmt)} по {sun.strftime(fmt)}"
    if vindex is not None and hasattr(vindex, "find_note"):
        p = vindex.find_note(w_stem)
        if p and Path(p).exists():
            return Path(p)
    goals_dir = getattr(cfg, "goals_dir", None)
    if goals_dir:
        cand = Path(goals_dir) / f"{w_stem}.md"
        if cand.exists():
            return cand
    return None


def sync_tasks_ssot(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    write_vault: bool = False,
    lookback_days: int = 7,
    db_path: Path = DB_PATH,
    write_report: bool = True,
    write_block_ids: bool = False,
) -> dict[str, Any]:
    today = ref_day or date.today()
    init_db(db_path)

    sources: list[tuple[Path, str, str, bool]] = []
    for off in range(lookback_days, -1, -1):
        d = today - timedelta(days=off)
        dp = _find_day_note(cfg, vindex, d)
        if dp and dp.exists():
            sources.append((dp, d.isoformat(), "day", (off == 0)))

    wp = _find_week_note(cfg, vindex, today)
    if wp and wp.exists():
        sources.append((wp, today.isoformat(), "week", True))

    parsed_by_file: dict[Path, list[dict[str, Any]]] = {}
    resolved_by_file: dict[Path, dict[int, dict[str, Any]]] = {}
    synced_obs = 0
    created_cnt = 0

    with connect_db(db_path) as conn:
        for fpath, obs_iso, horizon, _ in sources:
            raw = fpath.read_text(encoding="utf-8-sig", errors="ignore")
            items = _parse_top_level_tasks(raw)
            parsed_by_file[fpath] = items
            resolved_by_file[fpath] = {}
            for it in items:
                res = upsert_task_ssot(
                    conn=conn,
                    title=it["title"],
                    norm_key=it["norm_key"],
                    status=it["status"],
                    obs_date_iso=obs_iso,
                    source_file=fpath.name,
                    horizon=horizon,
                    explicit_id=it["block_id"],
                    reason_tag=it["reason_tag"],
                )
                resolved_by_file[fpath][it["line_idx"]] = res
                synced_obs += 1
                if res.get("created"):
                    created_cnt += 1

        canonical_status_map: dict[str, str] = {}
        for r in conn.execute("SELECT task_id, status FROM tasks").fetchall():
            canonical_status_map[str(r["task_id"])] = str(r["status"])

    tagged_lines = 0
    closed_propagated = 0
    updated_files: list[str] = []

    if write_vault:
        for fpath, _, _, writable in sources:
            if not writable or not fpath.exists():
                continue
            raw = fpath.read_text(encoding="utf-8-sig", errors="ignore")
            nl = "\r\n" if "\r\n" in raw else "\n"
            lines = raw.replace("\r\n", "\n").splitlines()
            file_changed = False

            for it in parsed_by_file.get(fpath, []):
                l_idx = it["line_idx"]
                if not (0 <= l_idx < len(lines)):
                    continue
                res = resolved_by_file[fpath].get(l_idx)
                if not res:
                    continue
                tid = str(res["task_id"])
                canon_st = canonical_status_map.get(tid, str(res["status"]))

                cur_ln = lines[l_idx]
                m = CHECKBOX_LINE_RE.match(cur_ln)
                if not m:
                    continue
                pfx, mark, body = m.group(1), m.group(2), m.group(3).rstrip()
                new_mark = mark

                if canon_st == "done" and mark == " ":
                    new_mark = "x"
                    closed_propagated += 1
                elif canon_st == "cancelled" and mark == " ":
                    new_mark = "-"
                    closed_propagated += 1

                if write_block_ids:
                    if extract_block_id(body) is None:
                        body = f"{body} ^{tid}"
                        tagged_lines += 1
                else:
                    body = strip_block_id(body)

                new_ln = f"{pfx}[{new_mark}] {body}"
                if new_ln != cur_ln:
                    lines[l_idx] = new_ln
                    file_changed = True

            if file_changed:
                backup_file(fpath, tag="task_ssot_v2")
                out_txt = ("\n".join(lines) + ("\n" if raw.endswith(("\n", "\r\n")) else "")).replace("\n", nl)
                atomic_write_text(fpath, out_txt)
                updated_files.append(fpath.name)

    threshold = load_kaizen_defer_threshold()
    kaizen_alerts = get_kaizen_defer_alerts(threshold=threshold, db_path=db_path)
    summary = get_tasks_summary(db_path=db_path)

    log_audit(
        "task_ssot_sync",
        {
            "ref_day": today.isoformat(),
            "write_vault": write_vault,
            "sources": len(sources),
            "observations": synced_obs,
            "created": created_cnt,
            "tagged_lines": tagged_lines,
            "closed_propagated": closed_propagated,
            "kaizen_alerts": len(kaizen_alerts),
        },
        db_path=db_path,
    )

    if write_report:
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        now_s = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        rep_lines = [
            f"# Отчёт двусторонней синхронизации задач SQLite SSOT ({now_s})",
            f"- Режим записи в Vault: **{'APPLY (обновлены файлы)' if write_vault else 'READ-ONLY (только SQLite)'}**",
            f"- Просканировано источников (7 дн. + сегодня + неделя): **{len(sources)}** ; наблюдений: **{synced_obs}**",
            f"- Реестр SQLite (`tasks`): всего **{summary['total']}** (открыто: **{summary['open']}**, выполнено: **{summary['done']}**, отменено: **{summary['cancelled']}**)",
            f"- Проставлено `^tNNN`: **{tagged_lines}** ; автозакрыто связанных `[x]`: **{closed_propagated}**",
            f"- Порог переносов Кайдзен (5 Почему): **>= {threshold} дн.** ; сработало алертов: **{len(kaizen_alerts)}**",
            "",
            "## Задачи на разбор по Кайдзен (5 Почему — переносы >= порога)",
        ]
        if kaizen_alerts:
            for a in kaizen_alerts[:15]:
                rep_lines.append(
                    f"- `^{a['task_id']}` (переносов: **{a['defer_count']}**, с {a['first_seen_date']} по {a['last_seen_date']}): {a['title']}"
                )
        else:
            rep_lines.append("- Хронических переносов свыше порога не обнаружено.")
        atomic_write_text(REPORT_PATH, "\n".join(rep_lines).rstrip() + "\n")

    return {
        "ref_day": today.isoformat(),
        "write_vault": write_vault,
        "sources_count": len(sources),
        "observations": synced_obs,
        "created": created_cnt,
        "tagged_lines": tagged_lines,
        "closed_propagated": closed_propagated,
        "updated_files": updated_files,
        "summary": summary,
        "kaizen_threshold": threshold,
        "kaizen_alerts": kaizen_alerts,
        "report_path": str(REPORT_PATH),
    }


def _run_selftest() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ddir = root / "Дневник"
        gdir = root / "Цели"
        ddir.mkdir()
        gdir.mkdir()
        db_p = root / "test.sqlite"

        d1 = date(2026, 12, 27)
        d2 = date(2026, 12, 28)
        d3 = date(2026, 12, 29)
        d4 = date(2026, 12, 30)

        for d in (d1, d2, d3, d4):
            (ddir / f"{d.strftime('%d.%m.%Y')}.md").write_text(
                "## Приоритетные задачи на сегодня\n"
                "- [ ] Проект: подготовить спецификацию чистого ядра\n"
                "- [ ] Закрытая задача проверки\n",
                encoding="utf-8",
            )
        mon = d4 - timedelta(days=d4.weekday())
        sun = mon + timedelta(days=6)
        w_file = gdir / f"неделя с {mon.strftime('%d.%m.%Y')} по {sun.strftime('%d.%m.%Y')}.md"
        w_file.write_text(
            "## Задачи недели\n- [x] Закрытая задача проверки\n",
            encoding="utf-8",
        )

        class _FakeCfg:
            date_format = "%d.%m.%Y"
            daily_dir = ddir
            goals_dir = gdir

        r1 = sync_tasks_ssot(_FakeCfg(), None, ref_day=d4, write_vault=True, lookback_days=3, db_path=db_p, write_report=False)
        assert r1["tagged_lines"] == 0, f"ID ^tNNN не должны засорять Markdown: {r1}"
        assert r1["closed_propagated"] >= 1, f"Ожидалось двустороннее закрытие [x]: {r1}"
        assert len(r1["kaizen_alerts"]) == 1 and r1["kaizen_alerts"][0]["defer_count"] == 3, f"Ожидался Кайдзен-алерт (defer=3): {r1['kaizen_alerts']}"

        day4_txt = (ddir / "30.12.2026.md").read_text(encoding="utf-8")
        assert "^t" not in day4_txt and "- [x] Закрытая задача проверки" in day4_txt, f"Неверный текст дня:\n{day4_txt}"

        r2 = sync_tasks_ssot(_FakeCfg(), None, ref_day=d4, write_vault=True, lookback_days=3, db_path=db_p, write_report=False)
        assert r2["tagged_lines"] == 0 and r2["closed_propagated"] == 0, f"Нарушена идемпотентность: {r2}"
        assert r2["kaizen_alerts"][0]["defer_count"] == 3, f"defer_count вырос при повторе: {r2['kaizen_alerts']}"
        assert "^t" not in (ddir / "27.12.2026.md").read_text(encoding="utf-8"), "Архивный день не должен модифицироваться!"

    print("[SELFTEST task_ssot_sync] PASS (^tNNN, двустороннее [x], Кайдзен defer=3, идемпотентность PT2M, защита архива OK)", flush=True)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Двусторонняя синхронизация задач SQLite SSOT (^tNNN)")
    ap.add_argument("--apply", action="store_true", help="Записать ^tNNN и статусы [x] в заметки сегодня/недели")
    ap.add_argument("--selftest", action="store_true", help="Запустить изолированный E2E-тест")
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return 0

    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))
    from lego_core import FullVaultIndex, load_config
    cfg = load_config()
    vindex = FullVaultIndex.build(cfg)
    res = sync_tasks_ssot(cfg, vindex, ref_day=date.today(), write_vault=bool(args.apply))
    sm = res["summary"]
    print(
        f"[TASK_SSOT] режим={'APPLY' if args.apply else 'READ-ONLY'} ; источников={res['sources_count']} ; "
        f"задач в SQLite={sm['total']} (open={sm['open']}, done={sm['done']}, cancel={sm['cancelled']}) ; "
        f"тегов ^tNNN=+{res['tagged_lines']} ; автозакрыто [x]={res['closed_propagated']} ; "
        f"Кайдзен-алертов (>={res['kaizen_threshold']} дн.)={len(res['kaizen_alerts'])}"
    )
    for al in res["kaizen_alerts"][:5]:
        print(f"  – [KAIZEN {al['defer_count']}д] ^{al['task_id']}: {al['title'][:95]}")
    print(f"[OUT] Отчёт: {res['report_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

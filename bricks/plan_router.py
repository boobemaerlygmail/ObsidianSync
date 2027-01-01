import re
from datetime import date, datetime, timedelta
from pathlib import Path

from bricks.daily_writer import CHECKBOX_PREFIX_RE, insert_priority_tasks
from lego_core import (
    DAYS_RU,
    FENCE,
    MONTHS_RU,
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    is_near_duplicate_task,
    log,
    norm_dedup_key,
    norm_key,
    parse_note_date,
)

DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
WEEK_RE = re.compile(r"неделя с (\d{2}\.\d{2}\.\d{4}) по (\d{2}\.\d{2}\.\d{4})", flags=re.IGNORECASE)
MONTH_RE = re.compile(r"План на ([а-яА-ЯёЁ]+) (\d{4})", flags=re.IGNORECASE)
YEAR_RE = re.compile(r"План на (\d{4}) год", flags=re.IGNORECASE)
ANY_WEEK_HEAD_RE = re.compile(
    r"^\s*(?:[-*#]+\s*)?(?:На\s+)?\[\[(?:[^\]|]*/)?неделя с \d{2}\.\d{2}\.\d{4} по \d{2}\.\d{2}\.\d{4}",
    flags=re.IGNORECASE,
)


def _build_week_skeleton(mon: date, date_fmt: str) -> str:
    month_name = f"План на {MONTHS_RU.get(mon.month, '')} {mon.year}"
    day_lines = [f"[[{(mon + timedelta(days=i)).strftime(date_fmt)}]] - {DAYS_RU[i]}" for i in range(7)]
    return f"[[{month_name}]]\n\n" + "\n".join(day_lines) + "\n\n## 📋 Задачи недели\n"


def _ensure_week_link_in_month(month_path: Path, week_name: str, year_name: str) -> None:
    """Гарантирует наличие ссылки [[неделя с ...]] в плане месяца без дублирования чекбоксов задач."""
    if month_path.exists():
        text = month_path.read_text(encoding="utf-8-sig", errors="ignore")
        if week_name.lower() in text.lower():
            return
        backup_file(month_path, tag="monthlink")
        atomic_write_text(month_path, text.rstrip() + f"\n\n[[{week_name}]]\n")
    else:
        atomic_write_text(month_path, f"🧭 [[Цели на 55 лет]] -> [[{year_name}]]\n\n[[{week_name}]]\n")


def _insert_under_week_date(week_path: Path, target_dt: date, tasks: list[str], source_day_str: str, date_fmt: str = "%d.%m.%Y") -> int:
    """Вписывает событие конкретной даты в план недели с табуляцией без дублирующего чекбокса (SSOT в карточке дня)."""
    try:
        from bricks.ikigai_task_governor import filter_tasks_for_horizon
        tasks, _ = filter_tasks_for_horizon(list(tasks or []), horizon="week")
    except Exception:
        pass
    if not tasks:
        return 0
    mon = target_dt - timedelta(days=target_dt.weekday())
    target_str = target_dt.strftime(date_fmt)
    text = week_path.read_text(encoding="utf-8-sig", errors="ignore") if week_path.exists() else _build_week_skeleton(mon, date_fmt)

    lines = text.splitlines()
    date_anchor_re = re.compile(
        rf"^\s*(?:[-*]\s*)?(?:\[\[(?:[^\]|]*/)?{re.escape(target_str)}(?:\|[^\]]*)?\]\]|{re.escape(target_str)}\b)",
        flags=re.IGNORECASE,
    )
    in_fence, anchor_idx = False, None
    for i, line in enumerate(lines):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if not in_fence and date_anchor_re.match(line):
            anchor_idx = i
            break

    existing_cmp = [l.strip() for l in lines if l.strip()]
    fresh: list[str] = []
    for t in tasks:
        is_sub = t.startswith(("\t", "  "))
        plain = CHECKBOX_PREFIX_RE.sub("", t.strip()).strip()
        if not norm_dedup_key(plain):
            continue
        if any(is_near_duplicate_task(plain, ex) for ex in existing_cmp):
            continue
        existing_cmp.append(plain)
        if is_sub:
            fresh.append(f"\t\t– {plain}")
        else:
            fresh.append(f"\t{plain} *(из [[{source_day_str}]])*")

    if not fresh:
        return 0
    if week_path.exists():
        backup_file(week_path, tag="weekdate")

    if anchor_idx is not None:
        base_indent = len(lines[anchor_idx]) - len(lines[anchor_idx].lstrip())
        ins = anchor_idx + 1
        while ins < len(lines):
            cur = lines[ins]
            if not cur.strip() or cur.lstrip().startswith(FENCE) or re.match(r"^#{1,6}\s+", cur):
                break
            if (len(cur) - len(cur.lstrip())) > base_indent:
                ins += 1
                continue
            break
        for off, item in enumerate(fresh):
            lines.insert(ins + off, item)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[[{target_str}]] - {DAYS_RU[target_dt.weekday()]}")
        lines.extend(fresh)

    atomic_write_text(week_path, "\n".join(lines).rstrip() + "\n")
    log.info("План недели (слот %s) обновлен: %s (+%d)", target_str, week_path.name, len(fresh))
    return len(fresh)


def _insert_tasks_under_anchor(
    path: Path, anchor_re: re.Pattern, fallback_header: str, tasks: list[str], source_day_str: str, create_preamble: str
) -> int:
    try:
        from bricks.ikigai_task_governor import filter_tasks_for_horizon
        h_low = str(fallback_header or "").lower()
        horizon = "year" if "года" in h_low else ("month" if "месяца" in h_low else "week")
        tasks, _ = filter_tasks_for_horizon(list(tasks or []), horizon=horizon)
    except Exception:
        pass
    if not tasks:
        return 0
    text = path.read_text(encoding="utf-8-sig", errors="ignore") if path.exists() else create_preamble
    existing_cmp = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith(("\t", "  "))]
    fresh_lines: list[str] = []
    for t in tasks:
        if not norm_dedup_key(t):
            continue
        if not t.startswith("\t") and any(is_near_duplicate_task(t, ex) for ex in existing_cmp):
            continue
        if not t.startswith("\t"):
            existing_cmp.append(t)
        fresh_lines.append(f"{t} *(из [[{source_day_str}]])*" if not t.startswith("\t") else t)
    if not fresh_lines:
        return 0
    if path.exists():
        backup_file(path, tag="plan")

    lines = text.splitlines()
    in_fence, anchor_idx = False, None
    for i, line in enumerate(lines):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if not in_fence and anchor_re.match(line):
            anchor_idx = i
            break

    if anchor_idx is not None:
        last_item_idx = anchor_idx
        scan = anchor_idx + 1
        while scan < len(lines):
            cur = lines[scan]
            if cur.lstrip().startswith(FENCE) or re.match(r"^#{1,6}\s+", cur) or re.match(r"^\s*---+\s*$", cur) or ANY_WEEK_HEAD_RE.match(cur):
                break
            if cur.strip():
                last_item_idx = scan
            scan += 1
        for off, item in enumerate(fresh_lines):
            lines.insert(last_item_idx + 1 + off, item)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(fallback_header)
        lines.extend(fresh_lines)

    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
    log.info("План обновлен: %s (+%d задач)", path.name, len(fresh_lines))
    return len(fresh_lines)


def route_tasks_to_plans(cfg: Config, vindex: FullVaultIndex, day: date, norm_data: dict) -> tuple[int, set[str]]:
    if not cfg.enable_plan_router:
        return 0, set()

    cfg.goals_dir.mkdir(parents=True, exist_ok=True)
    cfg.daily_dir.mkdir(parents=True, exist_ok=True)
    day_str = day.strftime(cfg.date_format)
    routed_total = 0
    routed_group_keys: set[str] = set()

    for gkind, title, t_date, tasks in norm_data.get("task_groups", []):
        if not tasks:
            continue

        if gkind == "specific_date":
            date_str = t_date or (DATE_RE.search(title).group(1) if DATE_RE.search(title) else "")
            target_dt = parse_note_date(date_str, cfg.date_format) if date_str else None
            if target_dt is None or target_dt == day:
                continue

            day_path = cfg.daily_dir / f"{target_dt.strftime(cfg.date_format)}.md"
            added_day = insert_priority_tasks(cfg, day_path, target_dt, tasks, source_day_str=day_str, vindex=vindex)

            added_week = 0
            if cfg.route_to_week_note:
                mon = target_dt - timedelta(days=target_dt.weekday())
                week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
                w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
                added_week = _insert_under_week_date(w_path, target_dt, tasks, day_str, cfg.date_format)
                month_name = f"План на {MONTHS_RU.get(mon.month, '')} {mon.year}"
                _ensure_week_link_in_month(vindex.find_note(month_name) or (cfg.goals_dir / f"{month_name}.md"), week_name, f"План на {mon.year} год")

            routed_total += max(added_day, added_week)
            routed_group_keys.add(norm_key(title))
            continue

        wm = WEEK_RE.search(title)
        if wm or gkind == "week":
            if wm:
                week_name = f"неделя с {wm.group(1)} по {wm.group(2)}"
                try:
                    start_dt = datetime.strptime(wm.group(1), "%d.%m.%Y").date()
                except ValueError:
                    start_dt = day - timedelta(days=day.weekday())
            else:
                mon = day - timedelta(days=day.weekday())
                week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
                start_dt = mon

            month_name = f"План на {MONTHS_RU.get(start_dt.month, '')} {start_dt.year}"
            year_name = f"План на {start_dt.year} год"
            m_path = vindex.find_note(month_name) or (cfg.goals_dir / f"{month_name}.md")

            added_w, added_m = 0, 0
            if cfg.route_to_week_note:
                w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
                w_anchor = re.compile(r"^#{1,6}\s+.*Задачи недели", flags=re.IGNORECASE)
                added_w = _insert_tasks_under_anchor(w_path, w_anchor, "## 📋 Задачи недели", tasks, day_str, _build_week_skeleton(start_dt, cfg.date_format))

            if cfg.route_week_to_month_plan:
                m_anchor = re.compile(rf"^\s*(?:[-*#]+\s*)?(?:На\s+)?\[\[(?:[^\]|]*/)?{re.escape(week_name)}(?:\|[^\]]*)?\]\]\s*:?\s*$", flags=re.IGNORECASE)
                m_pre = f"🧭 [[Цели на 55 лет]] -> [[{year_name}]]\n\n[[{week_name}]]\n"
                added_m = _insert_tasks_under_anchor(m_path, m_anchor, f"[[{week_name}]]", tasks, day_str, m_pre)
            else:
                _ensure_week_link_in_month(m_path, week_name, year_name)

            routed_total += max(added_w, added_m)
            routed_group_keys.add(norm_key(title))
            continue

        mm = MONTH_RE.search(title)
        if mm or gkind == "month":
            m_name = f"План на {mm.group(1).lower()} {mm.group(2)}" if mm else f"План на {MONTHS_RU.get(day.month, '')} {day.year}"
            m_path = vindex.find_note(m_name) or (cfg.goals_dir / f"{m_name}.md")
            m_anchor = re.compile(r"^#{1,6}\s+.*Задачи месяца", flags=re.IGNORECASE)
            m_year = mm.group(2) if mm else str(day.year)
            m_pre = f"🧭 [[Цели на 55 лет]] -> [[План на {m_year} год]]\n\n## 📌 Задачи месяца\n"
            routed_total += _insert_tasks_under_anchor(m_path, m_anchor, "## 📌 Задачи месяца", tasks, day_str, m_pre)
            routed_group_keys.add(norm_key(title))
            continue

        ym = YEAR_RE.search(title)
        if ym or gkind == "year":
            y_val = ym.group(1) if ym else str(day.year)
            y_name = f"План на {y_val} год"
            y_path = vindex.find_note(y_name) or (cfg.goals_dir / f"{y_name}.md")
            y_anchor = re.compile(r"^#{1,6}\s+.*Задачи года", flags=re.IGNORECASE)
            y_pre = "🧭 [[Цели на 55 лет]]\n\n## 🎯 Задачи года\n"
            routed_total += _insert_tasks_under_anchor(y_path, y_anchor, "## 🎯 Задачи года", tasks, day_str, y_pre)
            routed_group_keys.add(norm_key(title))
            continue

    return routed_total, routed_group_keys

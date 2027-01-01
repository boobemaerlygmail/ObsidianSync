import calendar
import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

import requests

from bricks.daily_writer import CHECKBOX_PREFIX_RE, TASK_RE
from bricks.task_lifecycle import load_control_and_paused, strip_canonical_title
from bricks.tg_ingest import TelegramBotClient
from lego_core import (
    DAYS_RU,
    FENCE,
    MONTHS_RU,
    SCHEDULE_FILE,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    _ru_stem_sig,
    atomic_write_text,
    load_state,
    log,
    norm_dedup_key,
    sanitize_secret,
    save_state,
)

TIME_ALARM_RE = re.compile(r"⏰\s*([01]?\d|2[0-3]):([0-5]\d)")
TIME_PREP_RE = re.compile(r"(?:^|\s)(?:в|с|к|до)\s+([01]?\d|2[0-3]):([0-5]\d)\b", flags=re.IGNORECASE)
TIME_HEAD_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\b")
ANY_DAY_ANCHOR_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[\[(?:[^\]|]*/)?(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]*)?\]\]|(\d{2}\.\d{2}\.\d{4})\b)")

MONTHS_GEN_MAP = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
RU_EMBEDDED_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+(\d{4}))?\b",
    flags=re.IGNORECASE,
)
NUM_EMBEDDED_DATE_RE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})\b")

# Строгий порядок отправки: СЕГОДНЯ -> события по времени -> ЗАВТРА -> за 3 дня -> неделя -> месяц -> год
KIND_ORDER = {
    "day_morning": 0,
    "event_minus_10m": 1,
    "event_minus_1h": 2,
    "event_minus_3h": 3,
    "tomorrow_preview": 4,
    "control_morning": 5,
    "paused_morning": 6,
    "date_minus_3d": 7,
    "week_preview": 8,
    "month_preview": 9,
    "year_preview": 10,
}

SAFETY_CRITICAL_RE = re.compile(
    r"тормоз|шланг|авар|безопасн|незамедлител|срочно|экстрен|врач|скорая|утечк|пожар|#p1|🔥",
    flags=re.IGNORECASE,
)
LEGAL_DEADLINE_RE = re.compile(
    r"суд|претенз|иск|жалоб|фссп|гуфссп|дедлайн|договор|соглашен|ходатайств",
    flags=re.IGNORECASE,
)
STRATEGIC_LEVERAGE_RE = re.compile(
    r"архитектор|1\s*млрд|партнер|ассистент|порошин|олег|финанс|оплат|налог|счетчик|коммунальн",
    flags=re.IGNORECASE,
)
LOW_ROUTINE_RE = re.compile(
    r"мойк|помыть|пылесос|коврик|уборк|ягод|рецепт|карт[ау]\s+пятерочк|подарок|фарфор",
    flags=re.IGNORECASE,
)


def is_quiet_hours(dt: datetime | None = None) -> bool:
    cur = dt if dt is not None else datetime.now().astimezone()
    return cur.hour >= 22 or cur.hour < 5 or (cur.hour == 5 and cur.minute < 50)


def _normalize_machine_label(text: str) -> str:
    return re.sub(r"(^|[\s–\-•])машин(?=:)", r"\1Машина", text, flags=re.IGNORECASE)


def _clean_tg(text: str) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
    s = re.sub(r"\s*\*\(из\s+[^)]+\)\*", "", s, flags=re.IGNORECASE)
    s = CHECKBOX_PREFIX_RE.sub("", s).replace("**", "").strip()
    return _normalize_machine_label(s)


def _strip_leading_day_date(task: str, ed_str: str) -> str:
    s = re.sub(
        rf"^(?:в\s+(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)\s+)?{re.escape(ed_str)}[\s,:-]*",
        "",
        task,
        flags=re.IGNORECASE,
    ).strip()
    return s or task



TRIP_EVENT_RE = re.compile(
    r"\b(?:поездк\w*|поехать|ехать|выезд\w*|выехать|уехать|доехать|съездить|отвезти|заехать|"
    r"в\s+дорог\w*|аэропорт|вокзал|екатеринбург|тагил|тарасково|в\s+офис|на\s+работ\w*|на\s+встреч\w*|"
    r"к\s+мастер\w*|на\s+сто\b|к\s+шистов\w*|к\s+игор\w*|в\s+суд|в\s+фссп|в\s+банк|"
    r"на\s+савчук\w*|на\s+дач\w*|на\s+участ\w*|в\s+сдэк|забрать|выкупить|в\s+гости|праздну\w*)\b",
    flags=re.IGNORECASE,
)


def _format_event_first(task_text: str) -> str:
    """Выносит суть события в самое начало пуш-уведомления (для быстрого чтения за рулем)."""
    s = _strip_time_for_countdown(task_text).strip()
    if not s:
        return s
    m = re.match(r"^([^:]{2,35}):\s+(.+)$", s)
    if m:
        sphere, action = m.group(1).strip(), m.group(2).strip()
        if action:
            action = action[0].upper() + action[1:]
            return f"{action} ({sphere})"
    return s[0].upper() + s[1:]




def _build_pretrip_checklist(car_attention: list[str]) -> str:
    lines = [
        "Чек-лист перед поездкой:",
        "– телефон",
        "– документы",
        "– выключены ли все электроприборы дома",
        "– подготовлено все для места назначения (ключи, документы, одежда, инструменты)",
        "– техническое состояние агрегатов машины (особое внимание):",
    ]
    if car_attention:
        for ci in car_attention:
            lines.append(f"  – {ci}")
    else:
        lines.append("  – проверить уровень жидкостей, тормоза, свет и давление в шинах")
    return "\n".join(lines)


def _strip_time_for_countdown(task: str) -> str:
    # Убирает ведущее "с 16:00 " / "в 07:00 " / "⏰ 09:30 ", чтобы получилось "через 3 часа - празднуем день рождения у Тимура"
    s = re.sub(r"^(?:⏰\s*)?(?:(?:в|с|к|до)\s+)?[01]?\d:[0-5]\d[\s,:-]*", "", task, flags=re.IGNORECASE).strip()
    s = re.sub(r":\s*(?:⏰\s*)?(?:(?:в|с|к|до)\s+)?[01]?\d:[0-5]\d\s+", ": ", s, count=1, flags=re.IGNORECASE).strip()
    return s or task


def extract_task_time(text: str) -> tuple[int, int] | None:
    plain = _clean_tg(text)
    for rx in (TIME_ALARM_RE, TIME_PREP_RE, TIME_HEAD_RE):
        m = rx.search(plain)
        if m:
            return int(m.group(1)), int(m.group(2))
    return None


def priority_score_task(text: str) -> tuple[int, int, str]:
    plain = _clean_tg(text)
    low_flag = bool(LOW_ROUTINE_RE.search(plain))
    if SAFETY_CRITICAL_RE.search(plain):
        tier = 0
    elif low_flag:
        tier = 4
    elif extract_task_time(plain) is not None or LEGAL_DEADLINE_RE.search(plain):
        tier = 1
    elif STRATEGIC_LEVERAGE_RE.search(plain):
        tier = 2
    else:
        tier = 3
    tm = extract_task_time(plain)
    time_rank = (tm[0] * 60 + tm[1]) if tm else 9999
    return (tier, time_rank, plain.lower())


def sort_tasks_by_priority(tasks: list[str]) -> list[str]:
    return sorted(tasks, key=priority_score_task)


def _dedup_near_similar(tasks: list[str]) -> list[str]:
    kept: list[tuple[str, set[str]]] = []
    for raw in tasks:
        clean = _clean_tg(raw)
        if not clean:
            continue
        canon = strip_canonical_title(clean)
        stems = {st for st in _ru_stem_sig(canon) if len(st) >= 4}
        merged_idx = None
        for idx, (prev_txt, prev_stems) in enumerate(kept):
            if norm_dedup_key(canon) == norm_dedup_key(strip_canonical_title(prev_txt)):
                merged_idx = idx
                break
            if stems and prev_stems:
                overlap = len(stems & prev_stems) / min(len(stems), len(prev_stems))
                if overlap >= 0.75:
                    merged_idx = idx
                    break
        if merged_idx is not None:
            if len(clean) > len(kept[merged_idx][0]):
                kept[merged_idx] = (clean, stems)
        else:
            kept.append((clean, stems))
    return [t for t, _ in kept]


def extract_embedded_date(text: str, default_year: int) -> date | None:
    plain = _clean_tg(text)
    m_ru = RU_EMBEDDED_DATE_RE.search(plain)
    if m_ru:
        day_num = int(m_ru.group(1))
        month_num = MONTHS_GEN_MAP.get(m_ru.group(2).lower())
        year_num = int(m_ru.group(3)) if m_ru.group(3) else default_year
        if month_num:
            try:
                return date(year_num, month_num, day_num)
            except ValueError:
                return None
    m_num = NUM_EMBEDDED_DATE_RE.search(plain)
    if m_num:
        try:
            return date(int(m_num.group(3)), int(m_num.group(2)), int(m_num.group(1)))
        except ValueError:
            return None
    return None


def last_sunday_of_prev_month(year: int, month: int) -> date:
    py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
    last_day = date(py, pm, calendar.monthrange(py, pm)[1])
    offset = (last_day.weekday() - 6) % 7
    return last_day - timedelta(days=offset)


def clamp_to_awake_window(fire_dt: datetime, window_min: int, kind: str) -> tuple[datetime, datetime, bool]:
    """Гарантирует, что ни одно напоминание не выйдет в тихие часы 22:00 - 05:50."""
    tz = fire_dt.tzinfo
    shifted_prev_evening = False
    if fire_dt.hour < 5 or (fire_dt.hour == 5 and fire_dt.minute < 50):
        if kind == "event_minus_3h":
            prev_day = fire_dt.date() - timedelta(days=1)
            fire_dt = datetime(prev_day.year, prev_day.month, prev_day.day, 21, 45, tzinfo=tz)
            shifted_prev_evening = True
        else:
            fire_dt = datetime(fire_dt.year, fire_dt.month, fire_dt.day, 5, 50, tzinfo=tz)
    elif fire_dt.hour >= 22:
        fire_dt = datetime(fire_dt.year, fire_dt.month, fire_dt.day, 21, 55, tzinfo=tz)

    expire_dt = fire_dt + timedelta(minutes=window_min)
    quiet_start = datetime(fire_dt.year, fire_dt.month, fire_dt.day, 21, 59, tzinfo=tz)
    if expire_dt > quiet_start:
        expire_dt = quiet_start
    if expire_dt < fire_dt:
        expire_dt = fire_dt
    return fire_dt, expire_dt, shifted_prev_evening




def _collect_week_tasks(cfg: Config, vindex: FullVaultIndex, mon: date) -> list[str]:
    week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
    w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
    if not w_path.exists():
        return []
    raw_items: list[str] = []
    in_fence, in_week_sec = False, False
    for line in w_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if re.match(r"^#{1,6}\s+", line):
            in_week_sec = "задачи недели" in line.lower()
            continue
        if in_week_sec:
            tm = TASK_RE.match(line)
            if tm and tm.group(1) == " " and tm.group(2).strip():
                raw_items.append(tm.group(2))
    tasks = sort_tasks_by_priority(_dedup_near_similar(raw_items))
    if not tasks:
        return tasks
    try:
        from bricks.chrono_sync_engine import _find_day_path, _parse_note_checkboxes, is_subsumed_by_done, compute_chrono_key
        dp = _find_day_path(cfg, vindex, target_day)
        done_texts: list[str] = []
        if dp and dp.exists():
            its = _parse_note_checkboxes(dp.read_text(encoding="utf-8-sig", errors="ignore"), include_cascade_block=False)
            done_texts = [x["clean"] for x in its if x["done"]]
        if done_texts:
            tasks = [t for t in tasks if not any(is_subsumed_by_done(t, dt, strict_horizon=False)[0] for dt in done_texts)]
        tasks.sort(key=lambda t: compute_chrono_key(t))
    except Exception:
        pass
    return tasks


def _collect_plan_tasks_by_name(cfg: Config, vindex: FullVaultIndex, plan_name: str) -> list[str]:
    p_path = vindex.find_note(plan_name) or (cfg.goals_dir / f"{plan_name}.md")
    if not p_path.exists():
        return []
    raw_items: list[str] = []
    in_fence = False
    for line in p_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        tm = TASK_RE.match(line)
        if tm and tm.group(1) == " " and tm.group(2).strip():
            raw_items.append(tm.group(2))
    return sort_tasks_by_priority(_dedup_near_similar(raw_items))


def _make_event(
    kind: str,
    fire_dt: datetime,
    window_min: int,
    target_label: str,
    text: str,
    key_seed: str,
    tasks: list[str],
    date_fmt: str = "%d.%m.%Y",
) -> dict:
    clamped_fire, clamped_expire, _ = clamp_to_awake_window(fire_dt, window_min, kind)
    rem_id = hashlib.sha1(f"{kind}|{clamped_fire.strftime('%Y-%m-%dT%H:%M')}|{key_seed}".encode("utf-8")).hexdigest()[:16]
    return {
        "id": rem_id,
        "kind": kind,
        "sort_order": KIND_ORDER.get(kind, 99),
        "fire_at_iso": clamped_fire.isoformat(timespec="minutes"),
        "fire_at_display": clamped_fire.strftime(f"{date_fmt} %H:%M"),
        "fire_at_ts": int(clamped_fire.timestamp()),
        "expire_at_ts": int(clamped_expire.timestamp()),
        "target_label": target_label,
        "tasks": tasks,
        "text": text[:3900],
    }


def build_reminder_schedule(
    cfg: Config,
    vindex: FullVaultIndex,
    now: datetime | None = None,
    horizon_days: int = 35,
) -> list[dict]:
    cur_now = now if now is not None else datetime.now().astimezone()
    tz = cur_now.tzinfo or datetime.now().astimezone().tzinfo
    today = cur_now.date()
    events: list[dict] = []
    extra_day_tasks: dict[date, list[str]] = defaultdict(list)
    seen_embedded: set[tuple[date, str]] = set()

    # 1. Годовые планы (в последнее воскресенье декабря предыдущего года в 21:00)
    for ty in (today.year, today.year + 1):
        y_name = f"План на {ty} год"
        y_tasks = _collect_plan_tasks_by_name(cfg, vindex, y_name)
        if not y_tasks:
            continue
        sun = last_sunday_of_prev_month(ty, 1)
        if today - timedelta(days=1) <= sun <= today + timedelta(days=horizon_days):
            fire_dt = datetime(sun.year, sun.month, sun.day, 21, 0, tzinfo=tz)
            body = f"🎯 На следующий год ({y_name}):\n" + "\n".join(f"– {t}" for t in y_tasks[:25])
            events.append(_make_event("year_preview", fire_dt, 55, y_name, body, f"year:{ty}", y_tasks[:25], cfg.date_format))

    # 2. Месячные планы (последнее воскресенье предыдущего месяца в 21:00) + встроенные даты (-3 дня и в день)
    cur_y, cur_m = today.year, today.month
    for step in range(3):
        m_idx = (cur_m - 1) + step
        ty, tm_num = cur_y + (m_idx // 12), (m_idx % 12) + 1
        m_name = f"План на {MONTHS_RU.get(tm_num, '')} {ty}"
        m_tasks = _collect_plan_tasks_by_name(cfg, vindex, m_name)
        if not m_tasks:
            continue

        sun = last_sunday_of_prev_month(ty, tm_num)
        if today - timedelta(days=1) <= sun <= today + timedelta(days=horizon_days):
            fire_dt = datetime(sun.year, sun.month, sun.day, 21, 0, tzinfo=tz)
            body = f"🗓️ На следующий месяц ({MONTHS_RU.get(tm_num, '')} {ty}):\n" + "\n".join(f"– {t}" for t in m_tasks[:25])
            events.append(_make_event("month_preview", fire_dt, 55, m_name, body, f"month:{ty}-{tm_num:02d}", m_tasks[:25], cfg.date_format))

        for t in m_tasks:
            ed = extract_embedded_date(t, default_year=ty)
            if not ed or ed < today - timedelta(days=1) or ed > today + timedelta(days=horizon_days + 1):
                continue
            dk = norm_dedup_key(t)
            if (ed, dk) in seen_embedded:
                continue
            seen_embedded.add((ed, dk))
            ed_str = ed.strftime(cfg.date_format)
            extra_day_tasks[ed].append(t)
            fd3 = ed - timedelta(days=3)
            if fd3 >= today - timedelta(days=1):
                fdt3 = datetime(fd3.year, fd3.month, fd3.day, 5, 50, tzinfo=tz)
                short_t = _strip_leading_day_date(t, ed_str)
                events.append(
                    _make_event("date_minus_3d", fdt3, 180, ed_str, f"⏰ {_format_event_first(short_t)} через 3 дня ({ed_str})", f"{ed_str}|{dk}", [short_t], cfg.date_format)
                )

    # 3. Недельные планы (воскресенье перед неделей в 21:00) + встроенные даты (-3 дня и в день)
    seen_weeks: set[date] = set()
    for off in range(horizon_days + 8):
        d = today + timedelta(days=off)
        mon = d - timedelta(days=d.weekday())
        if mon in seen_weeks:
            continue
        seen_weeks.add(mon)
        prev_sun = mon - timedelta(days=1)
        w_tasks = _collect_week_tasks(cfg, vindex, mon)
        if not w_tasks:
            continue
        if today - timedelta(days=1) <= prev_sun <= today + timedelta(days=horizon_days):
            w_span = f"с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
            fire_dt = datetime(prev_sun.year, prev_sun.month, prev_sun.day, 21, 0, tzinfo=tz)
            body = f"📆 На следующую неделю ({w_span}):\n" + "\n".join(f"– {t}" for t in w_tasks[:25])
            events.append(_make_event("week_preview", fire_dt, 55, f"неделя {w_span}", body, f"week:{mon.isoformat()}", w_tasks[:25], cfg.date_format))

        for t in w_tasks:
            ed = extract_embedded_date(t, default_year=mon.year)
            if not ed or ed < today - timedelta(days=1) or ed > today + timedelta(days=horizon_days + 1):
                continue
            dk = norm_dedup_key(t)
            if (ed, dk) in seen_embedded:
                continue
            seen_embedded.add((ed, dk))
            ed_str = ed.strftime(cfg.date_format)
            extra_day_tasks[ed].append(t)
            fd3 = ed - timedelta(days=3)
            if fd3 >= today - timedelta(days=1):
                fdt3 = datetime(fd3.year, fd3.month, fd3.day, 5, 50, tzinfo=tz)
                short_t = _strip_leading_day_date(t, ed_str)
                events.append(
                    _make_event("date_minus_3d", fdt3, 180, ed_str, f"⏰ {_format_event_first(short_t)} через 3 дня ({ed_str})", f"{ed_str}|{dk}", [short_t], cfg.date_format)
                )

    # 4. Собираем задачи по каждому дню заранее (включая +1 день ради утреннего блока "Завтра, дд.мм.гггг (день)")
    tasks_by_day: dict[date, list[str]] = {}
    for off in range(horizon_days + 2):
        d = today + timedelta(days=off)
        merged = sort_tasks_by_priority(_dedup_near_similar(_collect_tasks_for_day(cfg, vindex, d) + extra_day_tasks.get(d, [])))
        if merged:
            tasks_by_day[d] = merged[:25]

    car_attention = _collect_car_attention_items(cfg, vindex)
    # 5. Ежедневные (05:50), Завтра (05:50 вторым сообщением) и события по точному времени (-3ч, -1ч, -10м)
    for off in range(horizon_days + 1):
        d = today + timedelta(days=off)
        d_str = d.strftime(cfg.date_format)
        day_ru = DAYS_RU[d.weekday()]
        morning_dt = datetime(d.year, d.month, d.day, 5, 50, tzinfo=tz)

        day_tasks = tasks_by_day.get(d) or []
        if day_tasks:
            morning_lines = [f"⏰ Расписание на день ({d_str}, {day_ru}):"] + [f"– {t}" for t in day_tasks]
            events.append(_make_event("day_morning", morning_dt, 180, d_str, "\n".join(morning_lines), f"day:{d_str}", day_tasks, cfg.date_format))

            for t in day_tasks:
                tm = extract_task_time(t)
                if not tm:
                    continue
                hh, mm = tm
                hhmm = f"{hh:02d}:{mm:02d}"
                ev_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
                body_t = _strip_time_for_countdown(t)
                ev_head = _format_event_first(t)
                is_trip = bool(TRIP_EVENT_RE.search(t))
                seed = f"{d_str}|{hhmm}|{norm_dedup_key(t)}"
                seen_slots: set[int] = set()
                for kind, raw_fire, win_m, lbl_text in (
                    ("event_minus_3h", ev_dt - timedelta(hours=3), 90, f"⏰ {ev_head} через 3 часа"),
                    ("event_minus_1h", ev_dt - timedelta(hours=1), 45, f"⏰ {ev_head} через 1 час"),
                    ("event_minus_10m", ev_dt - timedelta(minutes=10), 9, f"⏰ {ev_head} через 10 минут"),
                ):
                    clamped_f, _, shifted_prev = clamp_to_awake_window(raw_fire, win_m, kind)
                    ts_slot = int(clamped_f.timestamp())
                    if ts_slot in seen_slots:
                        continue
                    seen_slots.add(ts_slot)
                    final_txt = f"⏰ {ev_head} завтра в {hhmm}" if shifted_prev else lbl_text
                    if kind == "event_minus_10m" and is_trip:
                        final_txt = final_txt + "\n\n" + _build_pretrip_checklist(car_attention)
                    events.append(_make_event(kind, raw_fire, win_m, f"{d_str} {hhmm}", final_txt, seed, [body_t], cfg.date_format))

        # Сообщение 2 в 05:50: "Завтра, дд.мм.гггг (день_недели):"
        tom = d + timedelta(days=1)
        tom_tasks = tasks_by_day.get(tom) or []
        if tom_tasks:
            tom_str = tom.strftime(cfg.date_format)
            tom_ru = DAYS_RU[tom.weekday()]
            clean_tom = [_strip_leading_day_date(x, tom_str) for x in tom_tasks]
            tom_lines = [f"Завтра, {tom_str} ({tom_ru}):"] + [f"– {x}" for x in clean_tom]
            events.append(
                _make_event("tomorrow_preview", morning_dt, 180, tom_str, "\n".join(tom_lines), f"tomorrow:{tom_str}", clean_tom, cfg.date_format)
            )

    # 6. Ежедневные утренние напоминания: 06:00 (🟥 К Контроль) и 06:05 (⏸️ Отложенные задачи) на 7 дней вперед
    c_items, p_items = load_control_and_paused(cfg, vindex)
    for off in range(min(horizon_days + 1, 8)):
        d = today + timedelta(days=off)
        d_str = d.strftime(cfg.date_format)
        if c_items:
            c_dt = datetime(d.year, d.month, d.day, 6, 0, tzinfo=tz)
            c_lines = [f'🟥 К Задачи на контроле ({d_str}):']
            c_plain: list[str] = []
            for it in c_items[:20]:
                tail = f' ({_clean_tg(it.sub_notes[-1])})' if it.sub_notes else ''
                txt_line = f'{_clean_tg(it.title)}{tail}'
                c_lines.append(f'– {txt_line}')
                c_plain.append(txt_line)
            events.append(_make_event('control_morning', c_dt, 180, d_str, '\n'.join(c_lines), f'ctrl:{d_str}', c_plain, cfg.date_format))
        if p_items:
            p_hdr, p_due = _select_paused_for_morning_v82(p_items, d)
            if p_due:
                p_dt = datetime(d.year, d.month, d.day, 6, 5, tzinfo=tz)
                p_lines = [f'⏸️ {p_hdr} ({d_str}):']
                p_plain: list[str] = []
                for it in p_due:
                    tail = f' ({_clean_tg(it.sub_notes[-1])})' if it.sub_notes else ''
                    txt_line = f'{_clean_tg(it.title)}{tail}'
                    p_lines.append(f'– {txt_line}')
                    p_plain.append(txt_line)
                events.append(_make_event('paused_morning', p_dt, 180, d_str, '\n'.join(p_lines), f'paused:{d_str}', p_plain, cfg.date_format))

    now_ts = int(cur_now.timestamp())
    active = [ev for ev in events if ev["expire_at_ts"] >= now_ts]
    active.sort(key=lambda ev: (ev["fire_at_ts"], KIND_ORDER.get(ev["kind"], 99)))
    return active


def export_and_sync_schedule(
    cfg: Config,
    vindex: FullVaultIndex,
    now: datetime | None = None,
    force_push: bool = False,
) -> list[dict]:
    cur_now = now if now is not None else datetime.now().astimezone()
    events = build_reminder_schedule(cfg, vindex, now=cur_now)
    payload = {
        "generated_at": cur_now.isoformat(timespec="seconds"),
        "quiet_hours": "22:00-05:50",
        "events_count": len(events),
        "events": events,
    }
    atomic_write_text(SCHEDULE_FILE, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    if cfg.cf_reminder_url and cfg.cf_reminder_key:
        ev_hash = hashlib.sha256(json.dumps(events, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        state = load_state()
        last_hash = str(state.get("last_schedule_hash") or "")
        last_push_ts = float(state.get("last_schedule_push_ts") or 0.0)
        now_ts = cur_now.timestamp()
        if not force_push and ev_hash == last_hash and (now_ts - last_push_ts) < 21600:
            return events
        try:
            resp = requests.post(
                f"{cfg.cf_reminder_url}/schedule",
                headers={"Authorization": f"Bearer {cfg.cf_reminder_key}"},
                json=payload,
                timeout=20,
            )
            resp.raise_for_status()
            state["last_schedule_hash"] = ev_hash
            state["last_schedule_push_ts"] = now_ts
            save_state(state)
            log.info("Расписание напоминаний (%d событий, hash=%s) выгружено в внешний таймер 24/7.", len(events), ev_hash)
        except Exception as exc:
            log.warning("Не удалось выгрузить расписание в внешний таймер 24/7: %s", sanitize_secret(str(exc), cfg.cf_reminder_key))
    return events


def run_reminders_tick(cfg: Config, vindex: FullVaultIndex, bot: TelegramBotClient, now: datetime | None = None) -> int:
    if not cfg.enable_reminders or cfg.allowed_chat_id is None:
        return 0
    cur_now = now if now is not None else datetime.now().astimezone()
    events = export_and_sync_schedule(cfg, vindex, now=cur_now)

    if cfg.cf_reminder_url and cfg.cf_reminder_key:
        return 0
    if is_quiet_hours(cur_now):
        return 0

    state = load_state()
    sent: dict[str, str] = dict(state.get("sent_reminders") or {})
    now_ts = int(cur_now.timestamp())
    sent_now = 0

    for ev in events:
        rid = ev["id"]
        if rid in sent:
            continue
        if ev["fire_at_ts"] <= now_ts <= ev["expire_at_ts"]:
            bot.send_message(cfg.allowed_chat_id, ev["text"])
            sent[rid] = cur_now.isoformat(timespec="seconds")
            sent_now += 1
            log.info("Отправлено напоминание [%s] (%s)", ev["kind"], ev["target_label"])

    cutoff = cur_now - timedelta(days=45)
    pruned: dict[str, str] = {}
    for k, v in sent.items():
        try:
            dt_v = datetime.fromisoformat(v)
            if dt_v.tzinfo is None:
                dt_v = dt_v.replace(tzinfo=cur_now.tzinfo)
            if dt_v >= cutoff:
                pruned[k] = v
        except ValueError:
            continue

    if sent_now > 0 or len(pruned) != len(sent):
        state["sent_reminders"] = pruned
        save_state(state)
    return sent_now


def format_daily_telegram_digest(cfg: Config, vindex: FullVaultIndex, now: datetime | None = None) -> list[str]:
    """Чистый пользовательский вывод для команды /reminders в Telegram (без служебного шума):
    Сообщение 1: только расписание на сегодня; Сообщение 2: расписание на завтра."""
    cur_now = now if now is not None else datetime.now().astimezone()
    today = cur_now.date()
    tom = today + timedelta(days=1)
    t_str, t_ru = today.strftime(cfg.date_format), DAYS_RU[today.weekday()]
    tom_str, tom_ru = tom.strftime(cfg.date_format), DAYS_RU[tom.weekday()]

    msgs: list[str] = []
    today_tasks = _collect_tasks_for_day(cfg, vindex, today)
    if today_tasks:
        msgs.append(f"⏰ Расписание на день ({t_str}, {t_ru}):\n" + "\n".join(f"– {t}" for t in today_tasks))
    else:
        msgs.append(f"⏰ Расписание на день ({t_str}, {t_ru}):\n– открытых задач на сегодня нет")

    tom_tasks = _collect_tasks_for_day(cfg, vindex, tom)
    if tom_tasks:
        clean_tom = [_strip_leading_day_date(x, tom_str) for x in tom_tasks]
        msgs.append(f"Завтра, {tom_str} ({tom_ru}):\n" + "\n".join(f"– {x}" for x in clean_tom))
    return msgs


def format_upcoming_reminders_text(events: list[dict], cloud_enabled: bool) -> str:
    """Инженерная сводка очереди таймеров для консоли PowerShell (--reminders-preview)."""
    mode = "внешний таймер 24/7 (Cloudflare)" if cloud_enabled else "локальный ПК (1-мин тик Windows)"
    lines = [f"[ТЕХ. ПРЕВЬЮ] Очередь таймера ({mode}, тихие часы 22:00-05:50, событий: {len(events)}):"]
    for ev in events[:25]:
        first = ev["text"].splitlines()[0]
        lines.append(f"– {ev['fire_at_display']} [{ev['kind']}] -> {first}")
    return "\n".join(lines)

# V64_CLEAN_REMINDERS_AND_CAR_CHECKLIST:
# 1) Чистый авто-чек-лист (только реальные дефекты + красные просрочки ТО, без покупок/СДЭК/ЛКП и без обрезки слов)
# 2) Жесткий фильтр неуместных напоминаний (игнор Отложенных/Контроля/Коуча/Каскада/прошлых дат/условных встреч)

_CAR_IGNORE_RE_V64 = re.compile(
    r"(?:выкуплен\w*|выкупить|выполнен\w*|заменен\w*|установлен\w*|wildberries|ozon|сдэк|"
    r"ультрафиолет\w*|ламп[аыу]|лкп\b|наполнител\w*|забрать\s+масло|руб\.|6400|помыть|мойк\w*)",
    flags=re.IGNORECASE,
)
_CAR_TECH_RE_V64 = re.compile(
    r"(?:тормоз\w*|двигател\w*|звук\s+в\s+работе|оборот\w*|падение\s+уровн\w*|теч[ьи]|утечк\w*|"
    r"оторван\w*|стук\w*|вибрац\w*|перегрев\w*|рулев\w*|подвеск\w*|аккумулятор\w*|генератор\w*|"
    r"топливн\w*|мкпп|кпп|фильтр\w*|ремень|грм|жидкост\w*|давлен\w*|шины|колес\w*|фара|свет)",
    flags=re.IGNORECASE,
)
_REM_SKIP_SEC_RE_V64 = re.compile(
    r"(?:задачи\s+и\s+планы|план\s+дня\b|невыполненн|отложен|сводка\s+изменен|на\s+контрол|оптимальный\s+план\s+дня|каскад\s+целей|сквозная\s+проверка)",
    flags=re.IGNORECASE,
)
_REM_CONDITIONAL_RE_V64 = re.compile(
    r"(?:⏸|при\s+подтвержден|^\s*\(условие|\(условие\s*\(|снято\s+с\s+контрол|отменен[оа]|выполнен[оа]\b)",
    flags=re.IGNORECASE,
)


def _smart_trim_v64(text: str, max_len: int = 190) -> str:
    s = re.sub(r"\s+", " ", text or "").strip()
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    for sep in (". ", "; "):
        pos = cut.rfind(sep)
        if pos >= int(max_len * 0.55):
            return cut[:pos].rstrip(" ,;:-") + "."
    pos_sp = cut.rfind(" ")
    if pos_sp > 40:
        return cut[:pos_sp].rstrip(" ,;:-") + "…"
    return cut.rstrip(" ,;:-") + "…"


def _collect_car_attention_items(cfg: Config, vindex: FullVaultIndex) -> list[str]:
    from pathlib import Path as _Path_v64
    items: list[str] = []
    seen: set[str] = set()

    rep_p = _Path_v64(__file__).resolve().parent.parent / "handoff" / "car_maintenance_report.md"
    if rep_p.exists():
        for ln in rep_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            st = ln.strip()
            if "🔴" in st:
                clean_r = _clean_tg(st.lstrip("–-• ").strip())
                clean_r = re.sub(r"\s*\(последняя замена:[^)]+\)", "", clean_r).strip()
                dk = norm_dedup_key(clean_r)
                if clean_r and dk and dk not in seen:
                    seen.add(dk)
                    items.append(_smart_trim_v64(clean_r, 140))

    p = vindex.find_note("Требуется сделать в машине") or (cfg.vault_root / "Обучение" / "На обработку" / "Требуется сделать в машине.md")
    if p and p.exists():
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        in_done_sec = False
        for ln in raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            if s.startswith("#"):
                in_done_sec = any(k in s.lower() for k in ("выполнен", "сделано", "архив", "история"))
                continue
            if in_done_sec or re.match(r"^(?:-\s*\[[xX\-]\]|✅)", s):
                continue

            body = ""
            m_dt = re.match(r"^(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\s+(.+)$", s)
            if m_dt:
                body = _clean_tg(m_dt.group(1))
            elif re.match(r"^(?:\d+\.\s+|[-–•]\s+)", s):
                body = _clean_tg(re.sub(r"^(?:\d+\.\s+|[-–•]\s+)", "", s))
            if not body:
                continue
            if _CAR_IGNORE_RE_V64.search(body):
                continue
            if not _CAR_TECH_RE_V64.search(body):
                continue
            dk = norm_dedup_key(body)
            if dk and dk not in seen:
                seen.add(dk)
                items.append(_smart_trim_v64(body, 195))
            if len(items) >= 6:
                break

    return items[:5]


def _is_task_valid_for_day_reminder_v64(task_text: str, target_day: date) -> bool:
    plain = _clean_tg(task_text)
    if not plain or _REM_CONDITIONAL_RE_V64.search(plain):
        return False
    ed = extract_embedded_date(plain, default_year=target_day.year)
    if ed is not None and ed != target_day:
        return False
    return True


def _collect_tasks_for_day(cfg: Config, vindex: FullVaultIndex, target_day: date) -> list[str]:
    d_str = target_day.strftime(cfg.date_format)
    raw_items: list[str] = []

    day_path = cfg.daily_dir / f"{d_str}.md"
    if day_path.exists():
        txt = day_path.read_text(encoding="utf-8-sig", errors="ignore")
        txt = re.sub(r"<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_START\s*-->[\s\S]*?<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_END\s*-->", "", txt)
        in_fence, skip_sec = False, False
        for line in txt.splitlines():
            if line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^#{1,6}\s+", line):
                skip_sec = bool(_REM_SKIP_SEC_RE_V64.search(line))
                continue
            if skip_sec:
                continue
            tm = TASK_RE.match(line)
            if tm and tm.group(1) == " " and tm.group(2).strip():
                cand = tm.group(2)
                if _is_task_valid_for_day_reminder_v64(cand, target_day):
                    raw_items.append(cand)

    mon = target_day - timedelta(days=target_day.weekday())
    week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
    w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
    if w_path.exists():
        wtxt = w_path.read_text(encoding="utf-8-sig", errors="ignore")
        wtxt = re.sub(r"<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_START\s*-->[\s\S]*?<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_END\s*-->", "", wtxt)
        in_fence, on_day = False, False
        for line in wtxt.splitlines():
            if line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^#{1,6}\s+", line) or re.match(r"^\s*---+\s*$", line):
                on_day = False
                continue
            am = ANY_DAY_ANCHOR_RE.match(line)
            if am and not TASK_RE.match(line):
                found_d = am.group(1) or am.group(2)
                on_day = found_d == d_str
                continue
            if not on_day or not line.strip():
                continue
            if line.strip().startswith(("✅", "- [x]", "- [X]", "- [-]")):
                continue
            tm = TASK_RE.match(line)
            if tm:
                if tm.group(1) == " " and tm.group(2).strip():
                    cand = tm.group(2)
                    if _is_task_valid_for_day_reminder_v64(cand, target_day):
                        raw_items.append(cand)
            elif line.startswith(("\t", "  ")):
                cand = line.strip()
                if _is_task_valid_for_day_reminder_v64(cand, target_day):
                    raw_items.append(cand)

    return sort_tasks_by_priority(_dedup_near_similar(raw_items))

# V66_REMINDER_SUBSUMPTION_GUARD: двойная защита — таймер не отправляет подшаги, уже поглощенные [x] задачами дня
# V82_SMART_PAUSED_REMINDERS: будни 06:05 только наступившие сроки (будущие/условные/мусор скрыты); воскресенье — ревизия
def _select_paused_for_morning_v82(p_items: list, target_day: date) -> tuple[str, list]:
    from bricks.dedup_core import find_action_trigger_dates, find_future_trigger_date, is_conditional_pause, is_garbage_task_line

    due_items = []
    review_items = []
    for it in p_items:
        title = str(getattr(it, "title", "") or "")
        subs = list(getattr(it, "sub_notes", None) or [])
        if is_garbage_task_line(title):
            continue
        full_txt = title + " " + " ".join(subs)
        if find_future_trigger_date(full_txt, target_day) is not None:
            continue
        if is_conditional_pause(full_txt):
            continue
        trig_dates = find_action_trigger_dates(full_txt)
        if trig_dates and any(td <= target_day for td in trig_dates):
            due_items.append(it)
        else:
            review_items.append(it)

    if target_day.weekday() == 6:
        return "Еженедельная ревизия отложенных задач", (due_items + review_items)[:10]
    return "Отложенные задачи (наступил срок)", due_items[:10]

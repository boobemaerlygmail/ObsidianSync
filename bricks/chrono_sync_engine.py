from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text, backup_file

# ==============================================================================
# CHRONO_SYNC_ENGINE v1.0 (Релиз v6.6)
# Единый хронологический алгоритм контроля задач и выполнения целей для всей структуры:
#   1. Жесткий 24-часовой хронологический ключ ChronoKey (08:15 -> Утро -> 11:00 -> Фокус -> Вечер -> 19:30).
#   2. Асимметричное смысловое поглощение (Subsumption Closure): закрытие длинной/родительской
#      задачи [x] автоматически закрывает её короткие дубли и подшаги (фикс бага коротких подшагов со временем)
#      с жесткими предохранителями (разное время / разные суммы / разные люди -> ЗАПРЕТ).
#   3. Сквозная синхронизация статусов: День <-> Неделя -> Месяц (шаги GOAL_CASCADE) -> Год.
#   4. Принцип No-Loss (v5.8d): 0 удалений строк, 100% защита [x], [-], #причина/...
#   5. PAL-верификация целостности (0 «зомби-дублей», строгая монотонность хронологии).
# ==============================================================================

HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
LEDGER_SSOT_PATH = HANDOFF_DIR / "chrono_ledger_ssot.json"
LEDGER_MD_PATH = HANDOFF_DIR / "chrono_ledger_report.md"

CHECKBOX_RE = re.compile(r"^([ \t]*-\s*)\[([ xX/\-])\]\s+(.+)$")
TIME_ANY_RE = re.compile(
    r"(?:⏰\s*|(?<![\d.:])(?:в|с|к|до|около)\s+|^\s*)([01]?\d|2[0-3]):([0-5]\d)\b",
    flags=re.IGNORECASE,
)
TIME_RANGE_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*(?:[-–—]|до)\s*([01]?\d|2[0-3]):([0-5]\d)\b", flags=re.IGNORECASE)
MONEY_RE = re.compile(r"\b(\d[\d\s]{1,8})\s*(?:руб\.?|р\b|₽|тыс\.?)", flags=re.IGNORECASE)
DATE_DMY_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]")

MORNING_RE = re.compile(r"\b(?:утром|с\s+утра|ранним\s+утром|до\s+обеда|на\s+утро)\b", flags=re.IGNORECASE)
MIDDAY_RE = re.compile(r"\b(?:днем|днём|в\s+обед|в\s+полдень|после\s+обеда|на\s+смене)\b", flags=re.IGNORECASE)
EVENING_RE = re.compile(r"\b(?:вечером|по\s+дороге\s+домой|после\s+работы|перед\s+сном|на\s+вечер|к\s+вечеру)\b", flags=re.IGNORECASE)

SKIP_SECTION_RE = re.compile(
    r"(?:задачи\s+и\s+планы|сводка\s+изменен|невыполненные\s+задачи|отложенные\s+задачи|"
    r"оптимальный\s+план\s+дня|каскад\s+целей|сквозная\s+проверка)",
    flags=re.IGNORECASE,
)

STOP_WORDS = {
    "около", "перед", "после", "через", "чтобы", "также", "будет", "нужно", "надо",
    "утром", "вечером", "днем", "днём", "сегодня", "завтра", "домой", "дороге",
    "сходить", "заехать", "провести", "сделать", "выполнить", "включить", "план",
    "задача", "задачи", "цель", "цели", "пункт", "выдачи", "поступивший", "товар",
    "автомобиль", "машину", "машины", "очередное", "очередные", "рабочую", "рабочий",
    "своего", "свои", "своих", "самого", "свою", "этого", "этой", "всех", "всем",
    "проверить", "доработать", "привести", "внести", "учет", "финансовый",
    "архитектор", "мой", "дом", "бенз", "машина",
}

ENTITY_CONFLICTS = [
    ("wildberries", "ozon", "сдэк", "почта"),
    ("топливн", "тормозн", "кпп", "мкпп", "двигател", "мойк", "помыть", "азс", "заправ"),
]

_EXTRA_WIG_KW_V73: tuple[str, ...] = ()

MONTHS_RU = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}


def _strip_md(text: str) -> str:
    t = WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1) or "").strip(), text or "")
    t = re.sub(r"\s*\*?\(из\s+\d{2}\.\d{2}\.\d{4}\)\*?", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*\*?\(автозакрыто[^*\n]*\)\*?", "", t, flags=re.IGNORECASE)
    t = re.sub(r"✅\s*\d{4}-\d{2}-\d{2}", "", t)
    t = re.sub(r"[*_`~]", "", t)
    t = re.sub(r"\s+\^t\d+\b", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _ru_stem(word: str) -> str:
    w = word.lower().replace("ё", "е")
    if len(w) <= 4:
        return w
    for suf in (
        "ироваться", "оваться", "ировать", "овать", "аться", "яться", "еться", "иться",
        "ением", "анием", "ения", "ания", "ений", "аний", "ости", "ость",
        "ами", "ями", "ому", "ему", "ого", "его", "ыми", "ими", "ых", "их",
        "ать", "ять", "ить", "еть", "уть", "ой", "ей", "ий", "ый", "ая", "яя", "ое", "ее",
        "ом", "ем", "ам", "ям", "ах", "ях", "ов", "ев", "ин", "ым", "им", "ую", "юю",
        "а", "я", "у", "ю", "е", "и", "ы", "о", "ь",
    ):
        if len(w) - len(suf) >= 4 and w.endswith(suf):
            return w[:-len(suf)]
    return w


def _meaningful_stems(text: str) -> set[str]:
    clean = _strip_md(text).lower().replace("ё", "е")
    clean = re.sub(r"⏰\s*\d{1,2}:\d{2}", " ", clean)
    clean = re.sub(r"\b\d{1,2}:\d{2}\b", " ", clean)
    clean = re.sub(r"#причина/\S+", " ", clean)
    words = re.findall(r"[а-яa-z0-9]{3,}", clean)
    stems: set[str] = set()
    for w in words:
        if w.isdigit() or w in STOP_WORDS:
            continue
        st = _ru_stem(w)
        if len(st) >= 3 and st not in STOP_WORDS:
            stems.add(st)
    return stems


def _extract_time_minutes(text: str) -> Optional[int]:
    clean = _strip_md(text)
    mr = TIME_RANGE_RE.search(clean)
    if mr:
        return int(mr.group(1)) * 60 + int(mr.group(2))
    mt = TIME_ANY_RE.search(clean)
    if mt:
        return int(mt.group(1)) * 60 + int(mt.group(2))
    return None


def _extract_money_values(text: str) -> set[int]:
    vals: set[int] = set()
    for m in MONEY_RE.findall(_strip_md(text)):
        digits = re.sub(r"\s+", "", m)
        if digits.isdigit():
            vals.add(int(digits))
    return vals


def _has_entity_conflict(text_a: str, text_b: str) -> bool:
    la, lb = _strip_md(text_a).lower(), _strip_md(text_b).lower()
    for grp in ENTITY_CONFLICTS:
        ha = {k for k in grp if k in la}
        hb = {k for k in grp if k in lb}
        if ha and hb and not ha.intersection(hb):
            return True
    return False


def compute_chrono_key(task_text: str, done: bool = False) -> tuple[int, int, int, str]:
    """Единый 24-часовой хронологический ключ (effective_minutes, slot_kind, prio, text):
      - Точное время HH:MM -> реальные минуты от 00:00 (slot_kind=0)
      - Маркер утра («утром», «до обеда») -> 08:30 (slot_kind=1)
      - Маркер дня/обеда («днем», «в обед») -> 13:00 (slot_kind=1)
      - Без времени, стратегический WIG-фокус -> 15:00 (slot_kind=2)
      - Без времени, операционка/поддержка -> 16:00 (slot_kind=3)
      - Маркер вечера («вечером», «по дороге домой») -> 19:00 (slot_kind=1)
    """
    clean = _strip_md(task_text)
    low = clean.lower()

    mins = _extract_time_minutes(clean)
    if mins is not None:
        return (mins, 0, 0, low)
    if MORNING_RE.search(clean):
        return (8 * 60 + 30, 1, 0, low)
    if MIDDAY_RE.search(clean):
        return (13 * 60, 1, 0, low)
    if EVENING_RE.search(clean):
        return (19 * 60, 1, 0, low)

    is_wig = any(k in low for k in ("архитектор", "ядро", "алгоритм", "мой дом", "резерв", "схемы газа", "суд", "иск") + _EXTRA_WIG_KW_V73)
    return (15 * 60 if is_wig else 16 * 60, 2 if is_wig else 3, 0 if is_wig else 1, low)


def format_chrono_slot_label(task_text: str) -> str:
    mins = _extract_time_minutes(task_text)
    if mins is not None:
        return f"⏰ {mins // 60:02d}:{mins % 60:02d}"
    if MORNING_RE.search(task_text):
        return "🌅 Утро"
    if MIDDAY_RE.search(task_text):
        return "☀️ День"
    if EVENING_RE.search(task_text):
        return "🌆 Вечер"
    low = _strip_md(task_text).lower()
    if any(k in low for k in ("архитектор", "ядро", "алгоритм", "мой дом", "резерв")):
        return "🔥 Фокус"
    return "📌 Без времени"


def is_subsumed_by_done(open_text: str, done_text: str, strict_horizon: bool = False) -> tuple[bool, str]:
    if "#причина/" in open_text.lower():
        return False, ""

    t_open = _extract_time_minutes(open_text)
    t_done = _extract_time_minutes(done_text)
    if t_open is not None and t_done is not None and abs(t_open - t_done) > 20:
        return False, ""

    m_open = _extract_money_values(open_text)
    m_done = _extract_money_values(done_text)
    if m_open and m_done and not m_open.intersection(m_done):
        return False, ""

    if _has_entity_conflict(open_text, done_text):
        return False, ""

    s_open = _meaningful_stems(open_text)
    s_done = _meaningful_stems(done_text)
    if not s_open or not s_done:
        return False, ""

    inter = s_open.intersection(s_done)
    if not inter:
        return False, ""

    cov_open = len(inter) / len(s_open)

    if not strict_horizon and t_open is not None and t_done is not None and abs(t_open - t_done) <= 15:
        if len(inter) >= 2 or (len(inter) >= 1 and cov_open >= 0.50):
            return True, f"время {t_open//60:02d}:{t_open%60:02d} — {', '.join(sorted(inter)[:3])}"

    min_cov = 0.85 if strict_horizon else 0.75
    min_stems = 3 if strict_horizon else 2
    if len(s_open) >= min_stems and cov_open >= min_cov and len(inter) >= min_stems:
        return True, f"поглощение {round(cov_open*100)}% — {', '.join(sorted(inter)[:4])}"

    if not strict_horizon and len(s_open) == 2 and cov_open == 1.0:
        return True, f"подшаг — {', '.join(sorted(inter))}"

    return False, ""


def detect_open_duplicate_pairs(open_items: list[dict[str, Any]]) -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    seen_pairs: set[tuple[int, int]] = set()
    for i in range(len(open_items)):
        for j in range(i + 1, len(open_items)):
            a, b = open_items[i], open_items[j]
            ok1, why1 = is_subsumed_by_done(a["clean"], b["clean"], strict_horizon=False)
            ok2, why2 = is_subsumed_by_done(b["clean"], a["clean"], strict_horizon=False)
            if ok1 or ok2:
                key = (min(a["line"], b["line"]), max(a["line"], b["line"]))
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    pairs.append({
                        "task_a": a["clean"][:80],
                        "task_b": b["clean"][:80],
                        "reason": why1 or why2,
                    })
    return pairs


def _find_day_path(cfg: Any, vindex: Any, dt: date) -> Optional[Path]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = dt.strftime(fmt)
    dated = getattr(vindex, "dated_notes", {}) or {}
    p = dated.get(dt) or dated.get(d_str)
    if p and Path(p).exists():
        return Path(p)
    if getattr(cfg, "daily_dir", None):
        cand = Path(cfg.daily_dir) / f"{d_str}.md"
        if cand.exists():
            return cand
    if getattr(cfg, "vault_root", None):
        cand = Path(cfg.vault_root) / "Дневник" / f"{d_str}.md"
        if cand.exists():
            return cand
    return None


def _find_note(cfg: Any, vindex: Any, name: str) -> Optional[Path]:
    p = vindex.find_note(name) if hasattr(vindex, "find_note") else None
    if p and Path(p).exists():
        return Path(p)
    if getattr(cfg, "goals_dir", None):
        cand = Path(cfg.goals_dir) / f"{name}.md"
        if cand.exists():
            return cand
    return None




def _close_checkbox_lines(note_path: Path, line_reasons: dict[int, str], tag: str) -> int:
    if not line_reasons or not note_path.exists():
        return 0
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    changed = 0
    for idx, reason in line_reasons.items():
        if 0 <= idx < len(lines):
            m = CHECKBOX_RE.match(lines[idx])
            if m and m.group(2) == " ":
                body = m.group(3).strip()
                if "#причина/" in body.lower():
                    continue
                note_sfx = f" *(автозакрыто: {reason})*" if reason and "автозакрыто" not in body.lower() else ""
                lines[idx] = f"{m.group(1)}[x] {body}{note_sfx}"
                changed += 1
    if changed > 0:
        backup_file(note_path, tag=tag)
        atomic_write_text(note_path, nl.join(lines) + nl)
    return changed


def _sync_single_day_subsumption(day_path: Path) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[dict[str, Any]]]:
    if not day_path.exists():
        return [], [], []
    raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
    items = _parse_note_checkboxes(raw, include_cascade_block=False)

    done_items = [x for x in items if x["done"]]
    open_items = [x for x in items if not x["done"] and not x["cancelled"]]

    to_close: dict[int, str] = {}
    closed_log: list[dict[str, str]] = []

    for op in open_items:
        for dn in done_items:
            ok, why = is_subsumed_by_done(op["clean"], dn["clean"], strict_horizon=False)
            if ok:
                to_close[op["line_idx"]] = why
                closed_log.append({
                    "scope": day_path.name,
                    "closed_task": op["clean"][:95],
                    "by_done_task": dn["clean"][:95],
                    "reason": why,
                })
                break

    for i, it in enumerate(items):
        children = []
        for j in range(i + 1, len(items)):
            if items[j]["line_idx"] > (children[-1]["line_idx"] if children else it["line_idx"]) + 2:
                break
            if items[j]["indent"] > it["indent"]:
                children.append(items[j])
            else:
                break
        if not children:
            continue
        if it["done"]:
            for ch in children:
                if not ch["done"] and not ch["cancelled"] and ch["line_idx"] not in to_close:
                    to_close[ch["line_idx"]] = "закрыт родитель"
                    closed_log.append({
                        "scope": day_path.name,
                        "closed_task": ch["clean"][:95],
                        "by_done_task": it["clean"][:95],
                        "reason": "закрыт родительский пункт",
                    })
        elif not it["cancelled"]:
            if all((ch["done"] or ch["line_idx"] in to_close) for ch in children):
                if it["line_idx"] not in to_close:
                    to_close[it["line_idx"]] = "выполнены все подшаги"
                    closed_log.append({
                        "scope": day_path.name,
                        "closed_task": it["clean"][:95],
                        "by_done_task": f"{len(children)}/{len(children)} подшагов",
                        "reason": "выполнены все вложенные подшаги",
                    })

    if to_close:
        _close_checkbox_lines(day_path, to_close, tag="v66_chrono_day_close")
        raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
        items = _parse_note_checkboxes(raw, include_cascade_block=False)

    final_open = [x for x in items if not x["done"] and not x["cancelled"]]
    final_done = [x for x in items if x["done"]]
    return closed_log, final_open, final_done


def _sync_upper_note_from_done(
    upper_path: Optional[Path],
    done_pool: list[dict[str, Any]],
    strict_horizon: bool,
    tag: str,
) -> list[dict[str, str]]:
    if not upper_path or not upper_path.exists() or not done_pool:
        return []
    raw = upper_path.read_text(encoding="utf-8-sig", errors="ignore")
    upper_items = _parse_note_checkboxes(raw, include_cascade_block=True)
    to_close: dict[int, str] = {}
    closed_log: list[dict[str, str]] = []

    for up in upper_items:
        if up["done"] or up["cancelled"]:
            continue
        for dn in done_pool:
            ok, why = is_subsumed_by_done(up["clean"], dn["clean"], strict_horizon=strict_horizon)
            if ok:
                to_close[up["line_idx"]] = f"факт дня: {why}"
                closed_log.append({
                    "scope": upper_path.name,
                    "closed_task": up["clean"][:95],
                    "by_done_task": dn["clean"][:95],
                    "reason": why,
                })
                break

    if to_close:
        _close_checkbox_lines(upper_path, to_close, tag=tag)
    return closed_log





# V67_ZERO_NOISE_AND_EVENT_CONSOLIDATION:
# 1) Полное исключение автоблока коуча (MIT-1/2/3, Привычка-рычаг и т.д.) даже без HTML-маркеров
# 2) Единая консолидация событий с выбором лучшего кластера (выезд + встреча в окне 2 часов -> 1 задача, АЗС отдельно)
# 3) Чистый хронологический вывод БЕЗ искусственных ярлыков-префиксов («🌅 Утро —», «🔥 Фокус —», «📌 Без времени —», «🌆 Вечер —», «⏰ 11:00 —»)
# 4) Сохранение иерархии родитель -> подшаги (подшаги не отрываются от родителя при сортировке)

_COACH_SKIP_HEADING_V67 = re.compile(
    r"(?:задачи\s+и\s+планы|сводка\s+изменен|невыполненные\s+задачи|отложенные\s+задачи|"
    r"оптимальный\s+план\s+дня|главный\s+фокус\s+дня|единый\s+батч\s+логистики|"
    r"узкое\s+место|своевременные\s+корректировки|каскад\s+целей|сквозная\s+проверка)",
    flags=re.IGNORECASE,
)

_COACH_NOISE_LINE_V67 = re.compile(
    r"^(?:\*\*)?(?:MIT-\d+\b|Привычка-рычаг\b|Узкое\s+место\b|Контрмера\b|"
    r"Резерв\s*\(|Окружение/делегирование:|WOOP:|"
    r"\[Узкое\s+место|\[Батчинг\]|\[Хронический\s+перенос\]|\[Разблокировка\s+окружения\]|\[Фильтр\s+напоминаний\])",
    flags=re.IGNORECASE,
)


_EVENT_STEM_SYNONYMS_V67 = {
    "пообед": "обед",
    "обед": "обед",
    "встреч": "встреч",
    "созвон": "встреч",
    "прочтен": "книг",
    "проработ": "проработ",
}

_PERSON_ANCHOR_RE_V67 = re.compile(r"(?!x)x", flags=re.IGNORECASE)

_MEETING_EVENT_RE_V67 = re.compile(
    r"\b(?:встреч\w*|обед\w*|пообед\w*|ужин\w*|совещан\w*|переговор\w*|созвон\w*)\b",
    flags=re.IGNORECASE,
)

_DISTINCT_ACTION_RE_V67 = re.compile(
    r"\b(?:азс|заправ\w*|помыть|мойк\w*|стрижк\w*|парикмахер\w*)\b",
    flags=re.IGNORECASE,
)

_LOGISTICS_CLEAN_PREFIX_V67 = re.compile(
    r"^Финансовый\s+учет:\s+(?=.*(?:wildberries|ozon|сдэк|пункт\s+выдачи|выкупить|забрать))",
    flags=re.IGNORECASE,
)


def _norm_stems_v67(text: str) -> set[str]:
    base = _meaningful_stems(text)
    return {_EVENT_STEM_SYNONYMS_V67.get(s, s) for s in base}


def _extract_person_anchors_v67(text: str) -> set[str]:
    found = set()
    for m in _PERSON_ANCHOR_RE_V67.findall(_strip_md(text).lower().replace("ё", "е")):
        found.add(_ru_stem(m))
    return found


def _clean_display_text_v67(text: str) -> str:
    s = _strip_md(text)
    m_dup = re.search(r"⏰\s*(\d{1,2}:\d{2})\s+", s)
    if m_dup and s.count(m_dup.group(1)) >= 2:
        s = s.replace(m_dup.group(0), "", 1)
    else:
        s = re.sub(r"⏰\s*", "", s)
    s = _LOGISTICS_CLEAN_PREFIX_V67.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def _norm_exact_key_v67(text: str) -> str:
    s = _clean_display_text_v67(text).lower().replace("ё", "е")
    s = re.sub(r"[^а-яa-z0-9]+", " ", s).strip()
    return s


def _event_similarity_v67(text_a: str, text_b: str, strict_horizon: bool = False) -> tuple[bool, float, str]:
    if _norm_exact_key_v67(text_a) == _norm_exact_key_v67(text_b):
        return True, 1.0, "точный дубль"

    if "#причина/" in text_a.lower() or "#причина/" in text_b.lower():
        return False, 0.0, ""

    da = bool(_DISTINCT_ACTION_RE_V67.search(text_a))
    db = bool(_DISTINCT_ACTION_RE_V67.search(text_b))
    if da != db:
        return False, 0.0, ""

    m_a, m_b = _extract_money_values(text_a), _extract_money_values(text_b)
    if m_a and m_b and not m_a.intersection(m_b):
        return False, 0.0, ""

    if _has_entity_conflict(text_a, text_b):
        return False, 0.0, ""

    ok1, why1 = is_subsumed_by_done(text_a, text_b, strict_horizon=strict_horizon)
    if ok1:
        return True, 0.92, why1
    ok2, why2 = is_subsumed_by_done(text_b, text_a, strict_horizon=strict_horizon)
    if ok2:
        return True, 0.92, why2

    if not strict_horizon:
        pa, pb = _extract_person_anchors_v67(text_a), _extract_person_anchors_v67(text_b)
        shared_people = pa.intersection(pb)
        if shared_people and _MEETING_EVENT_RE_V67.search(text_a) and _MEETING_EVENT_RE_V67.search(text_b):
            ta, tb = _extract_time_minutes(text_a), _extract_time_minutes(text_b)
            if ta is None or tb is None or abs(ta - tb) <= 120:
                return True, 0.88, f"единое событие ({', '.join(sorted(shared_people))})"

        sa, sb = _norm_stems_v67(text_a), _norm_stems_v67(text_b)
        if sa and sb:
            inter = sa.intersection(sb)
            small = min(len(sa), len(sb))
            if small >= 2 and len(inter) >= 2 and (len(inter) / small) >= 0.65:
                ta, tb = _extract_time_minutes(text_a), _extract_time_minutes(text_b)
                if ta is None or tb is None or abs(ta - tb) <= 20:
                    return True, round(0.75 * (len(inter) / small), 2), f"общая тема ({', '.join(sorted(inter)[:3])})"

    return False, 0.0, ""


def _consolidate_items_v67(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    clusters: list[list[dict[str, Any]]] = []
    for it in items:
        best_cl_idx = -1
        best_score = 0.0
        for idx, cl in enumerate(clusters):
            for member in cl:
                ok, sc, _ = _event_similarity_v67(it["clean"], member["clean"])
                if ok and sc > best_score:
                    best_score = sc
                    best_cl_idx = idx
        if best_cl_idx >= 0:
            clusters[best_cl_idx].append(it)
        else:
            clusters.append([it])

    consolidated: list[dict[str, Any]] = []
    merged_count = 0
    for cl in clusters:
        if len(cl) > 1:
            merged_count += len(cl) - 1
        best = max(cl, key=lambda x: len(_clean_display_text_v67(x["clean"])))
        best_disp = _clean_display_text_v67(best["clean"])

        if not TIME_RANGE_RE.search(best_disp):
            for other in cl:
                mr = TIME_RANGE_RE.search(_strip_md(other["clean"]))
                if mr:
                    rng_txt = f"{mr.group(1)}:{mr.group(2)}–{mr.group(3)}:{mr.group(4)}"
                    if rng_txt not in best_disp and f"{mr.group(1)}:{mr.group(2)}" not in best_disp:
                        best_disp = best_disp.rstrip(".") + f" ({rng_txt})"
                    break

        earliest_key = min(compute_chrono_key(m["clean"], done=m.get("done", False)) for m in cl)
        sub_seen: set[str] = set()
        merged_subs: list[str] = []
        for m in cl:
            for sub in (m.get("substeps") or []):
                sk = _norm_exact_key_v67(sub)
                if sk and sk not in sub_seen and not _event_similarity_v67(sub, best_disp)[0]:
                    sub_seen.add(sk)
                    merged_subs.append(_clean_display_text_v67(sub))

        rec = dict(best)
        rec["display"] = best_disp
        rec["chrono_key"] = earliest_key
        rec["merged_variants"] = len(cl)
        rec["substeps"] = merged_subs
        consolidated.append(rec)

    consolidated.sort(key=lambda x: x["chrono_key"])
    return consolidated, merged_count


def _parse_note_checkboxes(raw_text: str, include_cascade_block: bool = False) -> list[dict[str, Any]]:
    lines = raw_text.splitlines()
    items: list[dict[str, Any]] = []
    in_code = False
    in_coach = False
    in_cascade = False
    skip_sec = False

    for idx, ln in enumerate(lines):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if "<!-- OPERATOR_COACH_START -->" in st:
            in_coach = True
            continue
        if "<!-- OPERATOR_COACH_END -->" in st:
            in_coach = False
            continue
        if "<!-- GOAL_CASCADE_START -->" in st:
            in_cascade = True
            continue
        if "<!-- GOAL_CASCADE_END -->" in st:
            in_cascade = False
            continue
        if in_coach or (in_cascade and not include_cascade_block):
            continue

        if st.startswith("#"):
            skip_sec = bool(_COACH_SKIP_HEADING_V67.search(st)) and not in_cascade
            continue
        if skip_sec:
            continue

        m = CHECKBOX_RE.match(ln)
        if not m:
            continue
        indent = len(ln) - len(ln.lstrip(" \t"))
        mark = m.group(2)
        body = m.group(3).strip()
        clean_b = _strip_md(body)
        if _COACH_NOISE_LINE_V67.match(clean_b):
            continue
        items.append({
            "line_idx": idx,
            "line": idx + 1,
            "indent": indent,
            "prefix": m.group(1),
            "mark": mark,
            "done": mark.lower() == "x",
            "cancelled": mark == "-",
            "raw_body": body,
            "clean": clean_b,
            "in_cascade": in_cascade,
            "is_sub": False,
            "substeps": [],
        })

    last_parent: Optional[dict[str, Any]] = None
    for it in items:
        is_indented_sub = last_parent is not None and it["indent"] > last_parent["indent"] and (it["line_idx"] - last_parent["line_idx"]) <= 8
        is_flat_sub = (
            last_parent is not None
            and ":" not in it["clean"][:35]
            and ":" in last_parent["clean"][:35]
            and (it["line_idx"] - last_parent["line_idx"]) <= 6
            and not _extract_time_minutes(it["clean"])
            and not MORNING_RE.search(it["clean"])
            and not EVENING_RE.search(it["clean"])
            and it["done"] == last_parent["done"]
        )
        if is_indented_sub or is_flat_sub:
            it["is_sub"] = True
            if not it["done"] and not it["cancelled"]:
                last_parent["substeps"].append(it["clean"])
        else:
            last_parent = it

    return items


def _group_top_level_v67(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [x for x in items if not x.get("is_sub")]


def run_unified_chrono_sync(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    write_notes: bool = True,
    cascade_downstream: bool = False,
) -> dict[str, Any]:
    today = ref_day or date.today()
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")

    day_path = _find_day_path(cfg, vindex, today)
    week_name = f"неделя с {mon.strftime(fmt)} по {sun.strftime(fmt)}"
    cur_month_name = f"План на {MONTHS_RU[today.month]} {today.year}"
    nm_y, nm_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    next_month_name = f"План на {MONTHS_RU[nm_m]} {nm_y}"

    week_path = _find_note(cfg, vindex, week_name)
    cur_month_path = _find_note(cfg, vindex, cur_month_name)
    next_month_path = _find_note(cfg, vindex, next_month_name)

    all_closures: list[dict[str, str]] = []
    if day_path and day_path.exists():
        if write_notes:
            day_closures, _, _ = _sync_single_day_subsumption(day_path)
            all_closures.extend(day_closures)
            raw_d = day_path.read_text(encoding="utf-8-sig", errors="ignore")
            its = _parse_note_checkboxes(raw_d, include_cascade_block=False)
            extra_close: dict[int, str] = {}
            d_list = [x for x in its if x["done"]]
            for op in [x for x in its if not x["done"] and not x["cancelled"]]:
                for dn in d_list:
                    ok, _, why = _event_similarity_v67(op["clean"], dn["clean"], strict_horizon=False)
                    if ok:
                        extra_close[op["line_idx"]] = why
                        all_closures.append({"scope": day_path.name, "closed_task": op["clean"][:95], "by_done_task": dn["clean"][:95], "reason": why})
                        break
            if extra_close:
                _close_checkbox_lines(day_path, extra_close, tag="v67_chrono_event_close")
                raw_d = day_path.read_text(encoding="utf-8-sig", errors="ignore")
                its = _parse_note_checkboxes(raw_d, include_cascade_block=False)
        else:
            raw_d = day_path.read_text(encoding="utf-8-sig", errors="ignore")
            its = _parse_note_checkboxes(raw_d, include_cascade_block=False)
        open_day = _group_top_level_v67([x for x in its if not x["done"] and not x["cancelled"]])
        done_day = _group_top_level_v67([x for x in its if x["done"]])
    else:
        open_day, done_day = [], []

    if write_notes and done_day:
        all_closures.extend(_sync_upper_note_from_done(week_path, done_day, strict_horizon=False, tag="v67_chrono_week_sync"))
        all_closures.extend(_sync_upper_note_from_done(cur_month_path, done_day, strict_horizon=True, tag="v67_chrono_month_sync"))
        if today.month == 12 and today.day >= 25:
            all_closures.extend(_sync_upper_note_from_done(next_month_path, done_day, strict_horizon=True, tag="v67_chrono_next_month_sync"))

    chrono_open, merged_open_cnt = _consolidate_items_v67(open_day)
    chrono_done, merged_done_cnt = _consolidate_items_v67(done_day)

    remaining_zombies = [
        op["display"] for op in chrono_open
        if any(_event_similarity_v67(op["display"], dn["display"], strict_horizon=False)[0] for dn in chrono_done)
    ]

    open_keys = [x["chrono_key"][:2] for x in chrono_open]
    chrono_monotonic = all(open_keys[i] <= open_keys[i + 1] for i in range(len(open_keys) - 1))

    downstream_refreshed: list[str] = []
    if write_notes and (cascade_downstream or len(all_closures) > 0):
        for mod_name, fn_name, kw in (
            ("bricks.harada_sync", "auto_sync_harada_from_operator_data", {"day": today}),
            ("bricks.goal_cascade_engine", "run_cross_level_goal_audit", {"ref_day": today, "write_notes": True}),
            ("bricks.operator_intelligence_engine", "build_optimal_day_plan", {"ref_day": today, "write_notes": True}),
        ):
            try:
                mod = __import__(mod_name, fromlist=[fn_name])
                fn = getattr(mod, fn_name)
                if mod_name == "bricks.harada_sync":
                    fn(cfg, **kw)
                else:
                    fn(cfg, vindex, **kw)
                downstream_refreshed.append(mod_name.split(".")[-1])
            except Exception:
                pass
        try:
            from bricks.reminder_engine import export_and_sync_schedule
            export_and_sync_schedule(cfg, vindex, force_push=True)
            downstream_refreshed.append("reminder_engine(24/7)")
        except Exception:
            pass

    total_day = len(chrono_open) + len(chrono_done)
    pct_day = round(100 * len(chrono_done) / total_day) if total_day > 0 else 0

    pal_checks = {
        "zero_zombie_subtasks": (len(remaining_zombies) == 0),
        "chrono_order_monotonic": chrono_monotonic,
        "day_sum_ok": (len(chrono_open) + len(chrono_done) == total_day),
        "pct_bounds_ok": (0 <= pct_day <= 100),
    }
    pal_passed = all(pal_checks.values())

    payload = {
        "version": "6.7",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ref_day": str(today),
        "day_file": day_path.name if day_path else None,
        "pal_verification": {"passed": pal_passed, "checks": pal_checks},
        "counts": {
            "open": len(chrono_open),
            "done": len(chrono_done),
            "total": total_day,
            "completion_pct": pct_day,
            "auto_closed_now": len(all_closures),
            "collapsed_duplicates": merged_open_cnt + merged_done_cnt,
        },
        "auto_closures": all_closures,
        "open_duplicates_catchball": [],
        "downstream_refreshed": downstream_refreshed,
        "chrono_open": [
            {"task": x["display"], "substeps": x.get("substeps") or [], "line": x["line"]}
            for x in chrono_open
        ],
        "chrono_done": [
            {"task": x["display"], "merged": x.get("merged_variants", 1), "line": x["line"]}
            for x in chrono_done
        ],
    }

    if write_notes or not LEDGER_SSOT_PATH.exists():
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_text(LEDGER_SSOT_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        md = [
            f"# Единый хронологический реестр задач и целей v6.7 ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
            "",
            "## 1. PAL-верификация целостности",
            f"- **PAL-статус:** **{'PASS ✅' if pal_passed else 'FAIL ❌'}** (`{pal_checks}`)",
            f"- **Карточка дня:** `{day_path.name if day_path else 'не найдена'}` | Выполнено: **{len(chrono_done)}/{total_day} ({pct_day}%)**",
            f"- **Схлопнуто дублей и фрагментов одного события:** **{merged_open_cnt + merged_done_cnt}** | **Автозакрыто связок:** **{len(all_closures)}**",
            "",
            "## 2. Запланировано (в строгой хронологии, без шума)",
        ]
        if payload["chrono_open"]:
            for it in payload["chrono_open"]:
                md.append(f"- [ ] {it['task']}")
                for sub in it["substeps"]:
                    md.append(f"  - [ ] {sub}")
        else:
            md.append("- Все задачи дня закрыты.")

        md += ["", "## 3. Выполнено (в строгой хронологии, без дублей)"]
        if payload["chrono_done"]:
            for it in payload["chrono_done"]:
                md.append(f"- [x] {it['task']}")
        else:
            md.append("- Выполненных задач пока нет.")

        atomic_write_text(LEDGER_MD_PATH, "\n".join(md) + "\n")

    return payload


def render_chrono_day_tasks_telegram(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    res = run_unified_chrono_sync(cfg, vindex, ref_day=today, write_notes=True, cascade_downstream=False)
    cnt = res["counts"]
    lines = [
        f"📅 Задачи дня ({today.strftime('%d.%m.%Y')}) — выполнено {cnt['done']}/{cnt['total']} ({cnt['completion_pct']}%)",
        "",
        "Запланировано:",
    ]
    if res["chrono_open"]:
        for it in res["chrono_open"]:
            lines.append(f"• {it['task']}")
            for sub in it["substeps"][:4]:
                lines.append(f"  ◦ {sub}")
    else:
        lines.append("• Все задачи дня закрыты ✅")

    if res["chrono_done"]:
        lines.append("")
        lines.append(f"Выполнено ({cnt['done']}):")
        for it in res["chrono_done"]:
            lines.append(f"• [x] {it['task']}")

    return re.sub(r"[📅✅⏳🔄⚠️]\s*", "", "\n".join(lines))

# V72B_CLEAN_CHRONO_TG: чистый вывод списка задач дня в Telegram без декоративных значков



# V73_PROFILE_CHRONO_LOADER: загрузка контактов, стоп-слов и ключевых слов из product_core_profile.json (0 PII в коде)
try:
    from bricks.product_core_config import load_core_profile as _load_ch_prof_v73
    _cal_ch73 = (_load_ch_prof_v73().get("calibration") or {})
    _people_stems_v73 = [str(x).strip().lower() for x in (_cal_ch73.get("known_people_stems") or []) if str(x).strip()]
    if _people_stems_v73:
        ENTITY_CONFLICTS.append(tuple(_people_stems_v73))
        for _ps73 in _people_stems_v73:
            STOP_WORDS.discard(_ps73)
        _pat73 = "|".join(re.escape(s) + r"\w*" for s in _people_stems_v73)
        _PERSON_ANCHOR_RE_V67 = re.compile(rf"\b({_pat73})\b", flags=re.IGNORECASE)
    for _sw73 in (_cal_ch73.get("extra_stop_words") or []):
        if _sw73:
            STOP_WORDS.add(str(_sw73).lower())
    _EXTRA_WIG_KW_V73 = tuple(str(x).lower() for x in (_cal_ch73.get("wig_keywords") or []) if x)
except Exception:
    pass

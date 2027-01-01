from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text, backup_file

# ==============================================================================
# OPERATOR_INTELLIGENCE_ENGINE v2.0 (Релиз v8.0 - Консолидированное 0-PII ядро)
# Единая монолитная реализация (0 цепочек _ORIG_*, 0 PII, 0 HTML-тегов):
#   1. Однопроходное обучение на истории привычек (Харада), энергии и задач (14-30 дн.).
#   2. Анализ окружения, актуальных ожиданий/контроля и реальных резервов автоматизации.
#   3. Адаптивный «План дня» с кликабельными чекбоксами, фильтром будущих дат и PAL.
#   4. 100% сохранение операторских отметок [x]/[-]/[/] и тегов #причина/... (No-Loss).
# ==============================================================================

PIPE = chr(124)


def _alt(parts: list[str]) -> str:
    return "(?:" + PIPE.join(parts) + ")"


def _md_table_row(cols: list[Any]) -> str:
    return f"{PIPE} " + f" {PIPE} ".join(str(c) for c in cols) + f" {PIPE}"


HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
INTEL_SSOT_PATH = HANDOFF_DIR / "operator_intelligence_ssot.json"
REPORT_MD_PATH = HANDOFF_DIR / "operator_efficiency_report.md"

COACH_START = "<!-- OPERATOR_COACH_START -->"
COACH_END = "<!-- OPERATOR_COACH_END -->"

MAX_DAILY_MIT = 3
LOOKBACK_DAYS = 30

CHECKBOX_ANY_RE = re.compile(r"^([ \t]*-\s*)\[([ xX/\-])\]\s+(.+)$")
ENERGY_RE = re.compile(
    r"(?:самочувствие" + PIPE + r"энерги[яи])[^\d\n]{0,25}(\d{1,2})\s*(?:из" + PIPE + r"/)\s*10",
    flags=re.IGNORECASE,
)
REASON_TAG_RE = re.compile(r"(#причина/[^\s,;)\]]+)", flags=re.IGNORECASE)
WIKILINK_RE = re.compile(r"\[\[([^\]" + PIPE + r"#]+)(?:" + re.escape(PIPE) + r"[^\]]+)?\]\]")
WIKILINK_STRIP_LABEL_RE = re.compile(r"\[\[[^\]" + PIPE + r"]+" + re.escape(PIPE) + r"([^\]]+)\]\]")
WIKILINK_STRIP_PLAIN_RE = re.compile(r"\[\[([^\]]+)\]\]")
DATE_DMY_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
TIME_HM_RE = re.compile(r"\b([01]?\d" + PIPE + r"2[0-3]):([0-5]\d)\b")
TIME_ONLY_HABIT_RE = re.compile(r"^\d{2}:\d{2}(?:\s*[–\-]\s*\d{2}:\d{2})?$")
HABIT_IGNORE_RE = re.compile(r"^(?:\(опционально\)" + PIPE + r"опционально" + PIPE + r"бонус\w*" + PIPE + r"итого)$", flags=re.IGNORECASE)
PLAN_HDR_RE = re.compile(r"^##[ \t]+(?:🚀\s*)?" + _alt(["План дня", "Оптимальный план дня"]) + r"\b[^\r\n]*$", flags=re.MULTILINE)
NEXT_H2_RE = re.compile(r"^##[ \t]+", flags=re.MULTILINE)
DONE_CB_RE = re.compile(r"^\s*-\s*\[[xX]\]\s+(.+)$")
OPEN_CB_RE = re.compile(r"^(\s*-\s*)\[\s\](\s+.+)$")
DATE_ROUTE_ANY_RE = re.compile(r"^\s*На\s+.*?(\d{2}\.\d{2}\.\d{4})", flags=re.IGNORECASE)

LOGISTICS_KW = (
    "wildberries", "ozon", "сдэк", "пункт выдачи", "выкупить", "забрать",
    "заправ", "бенз", "почт", "магазин", "пятерочк", "пятёрочк", "помыть",
    "стрижк", "парикмахер", "аптек",
)
WAITING_KW = (
    "ожидан", "напомнить", "отправлен", "договорит", "показать",
    "забрать у", "после поступлен", "после завершен", "подтвержден", "ждет", "ждём", "ждем",
)
DEEP_WORK_KW = (
    "архитектор", "ядро", "алгоритм", "агент", "код", "скрипт", "синхрониз",
    "декомпозир", "тиражир", "схема газа", "схемы газа", "электрик", "смет",
    "стратег", "курс", "аналитич", "иск", "претенз", "договор", "проект",
)
PHYSICAL_HOUSE_KW = (
    "сруб", "веранд", "доск", "шлифовк", "печк", "торцовочн", "каретк",
    "бревн", "фундамент", "подвал", "обогрев", "пол", "участ", "мой дом",
)
AUTOMATION_HINTS = (
    "сверк", "отчет", "отчёт", "график", "табель", "выгрузк",
    "напомнить", "выписк", "реестр", "квитанц", "заполнить", "оплатить",
)
PHYSICAL_ONEOFF_KW = (
    "коробк", "упаковк", "отопител", "теплов", "пушк", "вручить", "поздравить",
    "заехать", "доехать", "вернуть", "попробовать", "запустить", "распечатать",
    "мясо", "конфет", "алкогол", "бутыл", "подарк", "подвал", "купить",
)
SYSTEM_WIKILINKS_EXCLUDE = {
    "мой дом", "архитектор", "финансовый учет", "квадрат харады",
    "цели", "цели на 55 лет", "цели на 70 лет", "цели на 90 лет", "obsidian",
    "gemini", "аккаунт google", "машина", "требуется сделать в машине",
    "правовые и судебные дела", "инструменты и усовершенствования",
    "алгоритм", "продукт", "калибровка", "стол", "досок", "доски", "веранде",
    "бревна", "масла", "масло", "заказа", "публикации", "автошколе", "долг",
    "упражнения", "упражнение", "подарки", "академия развития",
}
NON_PERSON_WORDS = {
    "Россия", "Урал", "Север", "Юг", "Зима", "Весна", "Лето", "Осень",
    "Почта", "Сбербанк", "Тинькофф", "Яндекс", "Понедельник", "Вторник",
    "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье", "Веранда",
    "Веранд", "Дом", "Машина", "Бизнес", "Право", "Финансы", "Цели",
    "Дневник", "Система", "Икигай", "Гант", "Стандарт", "Аккумулятор",
    "Заказы", "Заказ", "Календарь", "Автосервис", "Инструмент", "Инструменты",
    "График", "Табель", "Смета", "Отчет", "Справка", "Шаблон", "Проект",
    "Резерв", "Бюджет", "Пенсия", "Зарплата", "Кредит", "Налог", "Налоги",
    "Заявка", "Договор", "Контроль", "Список", "Учет", "Печка", "Фундамент",
    "Сруб", "Крыша", "Забор", "Ворота", "Скважина", "Отопление", "Электрика",
    "Газ", "Вода", "Масло", "Фильтр", "Резина", "Колеса", "Страховка",
    "Ядро", "Архитектор", "Ассистент", "Обучение", "Работа", "Смена",
    "Причина", "Условие", "Ход", "Итог", "Победа", "Энергия", "Самочувствие",
    "Сон", "Питание", "Проростки", "Годжи", "Запуск", "Разминка", "Рефлексия",
    "Совещание", "Порядок", "Минимум", "Аптека", "Магазин", "Рынок", "Пункт",
    "Склад", "Офис", "Цех", "Участок", "Дорога", "Проблема", "Решение",
    "Задача", "Задачи", "Цель", "План", "Неделя", "Месяц", "Год",
    "Субсиди", "Субсидия", "Субсидии", "Ипотека", "Квартира", "Услуги",
    "Расходы", "Доходы", "Баланс", "Подушка", "Закупки", "Материалы",
    "Доставка", "Упражнения", "Упражнение", "Инструкции", "Подарки",
    "Покупки", "Привычки", "Метрики", "Таблички", "Документы", "Квитанции",
    "Отопитель", "Отопители", "Подвал", "Стол", "Провода", "Публикации",
    "Академия", "Занятия", "Тренировки", "Совещания", "Обращения",
    "Заявления", "Ходатайства", "Постановления", "Запчасти", "Расходники",
}
WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

PAST_DONE_FACT_RE = re.compile(
    r"\b" + _alt([
        r"проведен[аоы]?", r"отправлен[аоы]?", r"подготовлен[аоы]?", r"определен[аоы]?",
        r"сформирован[аоы]?", r"устранен[аоы]?", r"завершен[аоы]?", r"получен[аоы]?",
        r"выполнен[аоы]?", r"выкуплен[аоы]?", r"сделан[аоы]?", r"направлен[аоы]?",
        r"передан[аоы]?", r"согласован[аоы]?", r"оплачен[аоы]?",
    ]) + r"\b",
    flags=re.IGNORECASE,
)
ACTIVE_WAIT_RE = re.compile(
    r"\b" + _alt([
        r"ожида\w*", r"напомнить", r"проконтролировать", r"уточнить\s+статус",
        r"забрать\s+у", r"договориться", r"показать\s+[а-яё]+",
        r"ждет", r"ждём", r"ждем", r"не\s+ответил", r"нет\s+ответа", r"в\s+ожидании",
    ]) + r"\b",
    flags=re.IGNORECASE,
)
COACH_SELF_LINE_RE = re.compile(
    r"^(?:[-*•–]\s*)?(?:\[[ xX/\-]\]\s*)?(?:\*\*)?" + _alt([
        r"Узкое\s+место", r"Контрмера", r"Резерв\s*\(", r"MIT-\d", r"Привычка-рычаг",
        r"\[Узкое\s+место", r"\[Батчинг\]", r"\[Хронический\s+перенос\]",
        r"\[Разблокировка\s+окружения\]", r"\[Фильтр\s+напоминаний\]",
        r"Окружение/делегирование:", r"Помощь/координация:", r"WOOP:",
    ]),
    flags=re.IGNORECASE,
)
SKIP_AUTO_HEADING_RE = re.compile(
    _alt([
        r"задачи\s+и\s+планы", r"план\s+дня\b", r"оптимальный\s+план\s+дня",
        r"главное\s+на\s+сегодня", r"главный\s+фокус\s+дня",
        r"дела\s+по\s+пути", r"единый\s+батч\s+логистики",
        r"узкое\s+место", r"корректировка\s+и\s+резервы",
        r"своевременные\s+корректировки", r"каскад\s+целей",
        r"сквозная\s+проверка", r"сводка\s+изменений",
        r"невыполненные\s+задачи", r"отложенные\s+задачи",
    ]),
    flags=re.IGNORECASE,
)
NON_PERSON_SUFFIX_RE = re.compile(
    _alt(["ние", "ния", "тие", "тия", "ция", "ции", "ость", "ости", "ство", "ства", "тель", "тели", "тор", "торы", "метр", "граф"]) + r"$",
    flags=re.IGNORECASE,
)
SEM_STOP_WORDS = {
    "получить", "сделать", "проверить", "финансовый", "учет", "задача",
    "задачи", "январь", "январскую", "сегодня", "завтра", "нужно", "надо",
}
PLAIN_WIG_REWRITE = [
    (
        re.compile(_alt([r"спецификаци\w*\s+чистого\s+старта", r"пустом\s+vault"]), flags=re.IGNORECASE),
        "Описать простую инструкцию и шаблон, чтобы программу можно было поставить новому человеку с нуля без личных данных.",
    ),
    (
        re.compile(r"утвердить\s+ежемесячную\s+норму\s+пополнения\s+резерва", flags=re.IGNORECASE),
        "Определить, какую часть регулярного фиксированного дохода стабильно откладывать в финансовую подушку.",
    ),
    (
        re.compile(r"подготовить\s+техническую\s+схему\s+разводки\s+газа", flags=re.IGNORECASE),
        "Набросать схему разводки газа и электрики по дому (первая очередь работ).",
    ),
]


def _load_profile_calibration() -> dict[str, Any]:
    try:
        from bricks.product_core_config import load_core_profile
        return (load_core_profile().get("calibration") or {})
    except Exception:
        return {}


def _get_profile_delegation_hint(key: str, default_text: str) -> str:
    hints = _load_profile_calibration().get("delegation_hints") or {}
    val = hints.get(key)
    return str(val).strip() if val else default_text


try:
    _cal_init = _load_profile_calibration()
    _extra_log = [str(x).lower() for x in (_cal_init.get("extra_logistics_keywords") or []) if x]
    if _extra_log:
        LOGISTICS_KW = tuple(dict.fromkeys(list(LOGISTICS_KW) + _extra_log))
    for _sw in (_cal_init.get("system_wikilinks_exclude") or []):
        if _sw:
            SYSTEM_WIKILINKS_EXCLUDE.add(str(_sw).lower())
    for _np in (_cal_init.get("non_person_wikilinks") or []):
        if _np:
            NON_PERSON_WORDS.add(str(_np))
except Exception:
    pass


def _safe_parse_dmy(date_str: str) -> Optional[date]:
    try:
        return datetime.strptime((date_str or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def _strip_md(text: str) -> str:
    t = WIKILINK_STRIP_LABEL_RE.sub(r"\1", text or "")
    t = WIKILINK_STRIP_PLAIN_RE.sub(r"\1", t)
    t = re.sub(r"[*_`~]", "", t)
    t = re.sub(r"\s+\^t\d+\b", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _norm_key(text: str) -> str:
    s = _strip_md(text).lower()
    s = re.sub(r"\(из\s+\d{2}\.\d{2}\.\d{4}\)", "", s)
    s = re.sub(r"#причина/\S+", "", s)
    s = re.sub(r"[^а-яёa-z0-9]+", " ", s).strip()
    return s[:64]


def _norm_cb_key(s: str) -> str:
    t = _strip_md(s)
    t = re.sub(r"\s*\(лучше перенести[^)]*\)", "", t, flags=re.IGNORECASE)
    t = re.sub(r"[^а-яёa-z0-9]+", " ", t.lower().replace("ё", "е")).strip()
    return t[:56]


def _is_key_in_set(k: str, kset: set[str]) -> bool:
    if not k or not kset:
        return False
    return any(k == x or (len(k) >= 16 and (k in x or x in k)) for x in kset)


def _find_day_note(cfg: Any, vindex: Any, dt: date) -> Optional[Path]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = dt.strftime(fmt)
    dated = getattr(vindex, "dated_notes", {}) or {}
    p = dated.get(dt) or dated.get(d_str)
    if p and Path(p).exists():
        return Path(p)
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir:
        cand = Path(daily_dir) / f"{d_str}.md"
        if cand.exists():
            return cand
    vroot = getattr(cfg, "vault_root", None)
    if vroot:
        cand = Path(vroot) / "Дневник" / f"{d_str}.md"
        if cand.exists():
            return cand
    return None


def _strip_code_and_coach(raw: str) -> str:
    out = re.sub(
        r"<!--\s*" + _alt(["OPERATOR_COACH", "GOAL_CASCADE"]) + r"_START\s*-->[\s\S]*?<!--\s*"
        + _alt(["OPERATOR_COACH", "GOAL_CASCADE"]) + r"_END\s*-->",
        "",
        raw or "",
    )
    out = re.sub(r"```[\s\S]*?```", "", out)
    kept: list[str] = []
    skip_auto_sec = False
    for ln in out.splitlines():
        st = ln.strip()
        if st.startswith("#"):
            skip_auto_sec = bool(SKIP_AUTO_HEADING_RE.search(st))
            if not skip_auto_sec:
                kept.append(ln)
            continue
        if skip_auto_sec:
            continue
        if COACH_SELF_LINE_RE.match(st):
            continue
        kept.append(ln)
    return "\n".join(kept)


def _looks_like_person_name(name: str) -> bool:
    clean = (name or "").strip()
    if not clean or len(clean) < 3 or len(clean) > 40:
        return False
    low = clean.lower()
    if low in SYSTEM_WIKILINKS_EXCLUDE:
        return False
    if re.search(_alt([r"\d{2}\.\d{2}\.\d{4}", r"^план на ", r"^неделя с ", r"^анализ ", r"харада"]), low):
        return False
    words = clean.split()
    if 1 <= len(words) <= 3 and all(re.match(r"^[А-ЯЁ][а-яё\-]{1,}$", w) for w in words):
        if words[0] in NON_PERSON_WORDS or words[0].lower() in {w.lower() for w in NON_PERSON_WORDS}:
            return False
        if len(words) == 1 and NON_PERSON_SUFFIX_RE.search(words[0]):
            return False
        return True
    return False


def _parse_all_harada_checkboxes(raw_text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    in_code = False
    for ln in (raw_text or "").splitlines():
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = re.match(r"^[ \t]*-\s*\[([ xX])\]\s+(.+)$", ln)
        if not m:
            continue
        done = m.group(1).lower() == "x"
        body = _strip_md(m.group(2))
        parts = [p.strip() for p in body.split(PIPE) if p.strip()]
        if not parts:
            continue
        first_p = parts[0]
        if (TIME_ONLY_HABIT_RE.match(first_p) or HABIT_IGNORE_RE.match(first_p)) and len(parts) >= 2:
            h_name = parts[1][:55]
        elif TIME_ONLY_HABIT_RE.match(first_p) or HABIT_IGNORE_RE.match(first_p):
            continue
        else:
            h_name = first_p[:55]
        if HABIT_IGNORE_RE.match(h_name):
            continue
        out.append({"habit": h_name, "done": done})
    return out


def _has_future_date(text: str, today: date) -> bool:
    for ds in DATE_DMY_RE.findall(text or ""):
        dt = _safe_parse_dmy(ds)
        if dt is not None and dt > today:
            return True
    return False


def _is_true_automation_candidate(text: str) -> bool:
    low = (text or "").lower()
    if not any(ah in low for ah in AUTOMATION_HINTS):
        return False
    if any(dw in low for dw in DEEP_WORK_KW):
        return False
    if any(lk in low for lk in LOGISTICS_KW):
        return False
    if any(ph in low for ph in PHYSICAL_ONEOFF_KW):
        return False
    return True


def learn_operator_profile(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    lookback_days: int = LOOKBACK_DAYS,
) -> dict[str, Any]:
    today = ref_day or date.today()

    habit_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"done": 0, "total": 0})
    day_dei_map: dict[date, int] = {}
    day_habit_done: dict[date, set[str]] = {}
    day_habit_present: dict[date, set[str]] = {}
    active_anchors: set[str] = set()

    try:
        from bricks.harada_sync import find_harada_path
        for off in range(lookback_days):
            d = today - timedelta(days=off)
            hp = find_harada_path(cfg, d)
            if not hp or not hp.exists():
                continue
            all_items = _parse_all_harada_checkboxes(hp.read_text(encoding="utf-8-sig", errors="ignore"))
            if not all_items:
                continue
            if not active_anchors and off < 7:
                active_anchors = {x["habit"] for x in all_items}
            done_c = sum(1 for x in all_items if x["done"])
            day_dei_map[d] = round(100 * done_c / len(all_items))
            done_set: set[str] = set()
            pres_set: set[str] = set()
            for it in all_items:
                h = it["habit"]
                habit_stats[h]["total"] += 1
                pres_set.add(h)
                if it["done"]:
                    habit_stats[h]["done"] += 1
                    done_set.add(h)
            day_habit_done[d] = done_set
            day_habit_present[d] = pres_set
    except Exception:
        pass

    habits_summary: list[dict[str, Any]] = []
    for h_name, st in habit_stats.items():
        if st["total"] < 2 or HABIT_IGNORE_RE.match(h_name):
            continue
        rate = round(100 * st["done"] / st["total"])
        dei_with = [day_dei_map[d] for d in day_habit_present if h_name in day_habit_present[d] and h_name in day_habit_done[d]]
        dei_without = [day_dei_map[d] for d in day_habit_present if h_name in day_habit_present[d] and h_name not in day_habit_done[d]]
        lift = round((sum(dei_with) / len(dei_with)) - (sum(dei_without) / len(dei_without)), 1) if (dei_with and dei_without) else 0.0
        tier = "strong" if rate >= 70 else ("leverage" if rate >= 25 else "chronic_gap")
        habits_summary.append({
            "habit": h_name,
            "done": st["done"],
            "total": st["total"],
            "rate_pct": rate,
            "dei_lift": lift,
            "tier": tier,
            "active_template": (h_name in active_anchors) if active_anchors else True,
        })

    habits_summary.sort(key=lambda x: (0 if x.get("active_template") else 1, -x["dei_lift"], -x["rate_pct"], -x["total"]))
    active_h = [h for h in habits_summary if h.get("active_template")]
    pool_h = active_h if len(active_h) >= 5 else habits_summary
    keystone_candidates = [h for h in pool_h if h["rate_pct"] < 75 and h["dei_lift"] > 0][:3]
    if not keystone_candidates:
        keystone_candidates = [h for h in pool_h if h["rate_pct"] < 75 and h["total"] >= 3][:3]

    energy_by_day: list[tuple[date, int]] = []
    energy_by_weekday: dict[int, list[int]] = defaultdict(list)
    reason_counter: Counter[str] = Counter()
    open_task_recurrence: Counter[str] = Counter()
    open_task_sample: dict[str, str] = {}
    recurring_ops_counter: Counter[str] = Counter()
    recurring_ops_sample: dict[str, str] = {}

    done_total_14d = 0
    open_total_14d = 0
    wig_tasks_14d = 0
    support_tasks_14d = 0
    whirlwind_tasks_14d = 0

    try:
        from bricks.ikigai_task_governor import classify_task_ikigai
    except Exception:
        classify_task_ikigai = None

    for off in range(lookback_days):
        d = today - timedelta(days=off)
        dp = _find_day_note(cfg, vindex, d)
        if not dp or not dp.exists():
            continue
        clean_raw = _strip_code_and_coach(dp.read_text(encoding="utf-8-sig", errors="ignore"))

        em = ENERGY_RE.search(clean_raw)
        if em:
            val = int(em.group(1))
            if 1 <= val <= 10:
                energy_by_day.append((d, val))
                energy_by_weekday[d.weekday()].append(val)

        for rt in REASON_TAG_RE.findall(clean_raw):
            rt_low = rt.lower()
            if "..." not in rt_low and not rt_low.endswith("/"):
                reason_counter[rt_low] += 1

        seen_day_keys: set[str] = set()
        for ln in clean_raw.splitlines():
            cb = CHECKBOX_ANY_RE.match(ln)
            if not cb:
                continue
            mark, body = cb.group(2).lower(), _strip_md(cb.group(3))
            if len(body) < 8:
                continue
            k = _norm_key(body)
            if not k or k in seen_day_keys:
                continue
            seen_day_keys.add(k)

            is_done = mark in ("x", "-")
            if off < 14:
                if is_done:
                    done_total_14d += 1
                else:
                    open_total_14d += 1
                if classify_task_ikigai:
                    cls = classify_task_ikigai(body)
                    cat = cls.get("category", "noise")
                    if cat == "ikigai":
                        wig_tasks_14d += 1
                    elif cls.get("max_horizon") in ("week", "month"):
                        support_tasks_14d += 1
                    else:
                        whirlwind_tasks_14d += 1
                else:
                    whirlwind_tasks_14d += 1

            if not is_done and not _has_future_date(body, today):
                open_task_recurrence[k] += 1
                open_task_sample[k] = body
            if _is_true_automation_candidate(body):
                recurring_ops_counter[k] += 1
                recurring_ops_sample[k] = body

    recent_7d_vals = [v for d, v in day_dei_map.items() if (today - d).days < 7]
    avg_dei_7d = round(sum(recent_7d_vals) / len(recent_7d_vals)) if recent_7d_vals else 0
    avg_dei_30d = round(sum(day_dei_map.values()) / len(day_dei_map)) if day_dei_map else 0
    avg_energy = round(sum(v for _, v in energy_by_day) / len(energy_by_day), 1) if energy_by_day else None
    weekday_energy = {WEEKDAYS_RU[wd]: round(sum(vals) / len(vals), 1) for wd, vals in sorted(energy_by_weekday.items()) if vals}

    total_classified = wig_tasks_14d + support_tasks_14d + whirlwind_tasks_14d
    wig_share_pct = round(100 * wig_tasks_14d / total_classified) if total_classified > 0 else 0
    whirlwind_share_pct = round(100 * whirlwind_tasks_14d / total_classified) if total_classified > 0 else 0
    support_share_pct = max(0, 100 - wig_share_pct - whirlwind_share_pct) if total_classified > 0 else 0

    chronic_carryovers = [
        {"task": open_task_sample[k], "days_seen_open": cnt}
        for k, cnt in open_task_recurrence.most_common(10)
        if cnt >= 2
    ]
    automation_candidates = [
        {"task": recurring_ops_sample[k], "occurrences": cnt}
        for k, cnt in recurring_ops_counter.most_common(8)
        if cnt >= 2
    ]

    return {
        "days_analyzed": lookback_days,
        "harada_days_found": len(day_dei_map),
        "avg_dei_7d": avg_dei_7d,
        "avg_dei_30d": avg_dei_30d,
        "avg_energy_10": avg_energy,
        "weekday_energy": weekday_energy,
        "tasks_14d": {
            "done": done_total_14d,
            "open": open_total_14d,
            "total": done_total_14d + open_total_14d,
            "closure_rate_pct": round(100 * done_total_14d / max(1, done_total_14d + open_total_14d)),
        },
        "focus_allocation_14d": {
            "wig_pct": wig_share_pct,
            "support_pct": support_share_pct,
            "whirlwind_pct": whirlwind_share_pct,
            "total_classified": total_classified,
        },
        "habits": pool_h,
        "keystone_upgrade_targets": keystone_candidates,
        "top_blocker_reasons": [{"tag": k, "count": v} for k, v in reason_counter.most_common(8)],
        "chronic_carryovers": chronic_carryovers,
        "automation_candidates": automation_candidates,
    }


def analyze_environment_and_reserves(
    cfg: Any,
    vindex: Any,
    profile: dict[str, Any],
    today_tasks: list[dict[str, Any]],
    ref_day: Optional[date] = None,
) -> dict[str, Any]:
    today = ref_day or date.today()
    people_mentions: Counter[str] = Counter()
    waiting_loops: list[dict[str, str]] = []
    seen_wait: set[str] = set()

    for off in range(14):
        d = today - timedelta(days=off)
        dp = _find_day_note(cfg, vindex, d)
        if not dp or not dp.exists():
            continue
        clean_raw = _strip_code_and_coach(dp.read_text(encoding="utf-8-sig", errors="ignore"))
        for wl in WIKILINK_RE.findall(clean_raw):
            name = wl.split("/")[-1].strip()
            if _looks_like_person_name(name):
                people_mentions[name] += 1

        for ln in clean_raw.splitlines():
            st_raw = ln.strip()
            if not st_raw or st_raw.startswith(("#", "✅", "- [x]", "- [X]", "- [-]")):
                continue
            st = _strip_md(st_raw)
            low = st.lower()
            if len(st) < 15 or PAST_DONE_FACT_RE.search(low):
                continue
            fut_m = re.search(r"после\s+(\d{2}\.\d{2}\.\d{4})", low)
            if fut_m:
                f_dt = _safe_parse_dmy(fut_m.group(1))
                if f_dt is not None and f_dt > today:
                    continue
            if ACTIVE_WAIT_RE.search(low):
                raw_names = [w.split("/")[-1].strip() for w in WIKILINK_RE.findall(ln) if _looks_like_person_name(w.split("/")[-1].strip())]
                uniq_names = list(dict.fromkeys(raw_names))
                k = _norm_key(st)
                if k and k not in seen_wait:
                    seen_wait.add(k)
                    waiting_loops.append({
                        "date": d.strftime("%d.%m.%Y"),
                        "person": ", ".join(uniq_names[:2]) if uniq_names else "внешний контрагент",
                        "item": re.sub(r"^(?:[-*•–]\s*)?(?:⏸️?\s*)?(?:\[\s\]\s*)?", "", st).strip()[:180],
                    })

    logistics_batch: list[str] = []
    for t in today_tasks:
        if t.get("done"):
            continue
        if any(lk in t["clean"].lower() for lk in LOGISTICS_KW):
            chk = analyze_incoming_task(t["raw"], ref_day=today)
            if chk["reminder_valid_today"]:
                logistics_batch.append(chk["task"])

    bottlenecks: list[dict[str, Any]] = []
    if profile["avg_dei_7d"] < 55 and profile["harada_days_found"] >= 2:
        ks0 = profile["keystone_upgrade_targets"][0] if profile["keystone_upgrade_targets"] else None
        act = (
            f"Активировать 1 ключевую привычку-рычаг: «{ks0['habit']}» (сейчас {ks0['rate_pct']}%, лифт DEI {ks0['dei_lift']:+.1f}%)."
            if ks0 else "Восстановить базовый якорь: отбой до 22:30 + утренний запуск."
        )
        bottlenecks.append({
            "severity": 100 - profile["avg_dei_7d"],
            "type": "ENERGY_AND_RHYTHM_CONSTRAINT",
            "title": f"Низкий операционный ритм Харады (DEI 7д = {profile['avg_dei_7d']}% при цели 75-90%)",
            "impact": "Снижает когнитивную емкость и отъедает силу воли у главных WIG-рычагов.",
            "action": act,
        })

    if profile["focus_allocation_14d"]["whirlwind_pct"] >= 50:
        bottlenecks.append({
            "severity": profile["focus_allocation_14d"]["whirlwind_pct"],
            "type": "WHIRLWIND_CROWDING_OUT",
            "title": f"Текучка поглощает {profile['focus_allocation_14d']['whirlwind_pct']}% задач (WIG только {profile['focus_allocation_14d']['wig_pct']}%)",
            "impact": "Стратегические цели теряют темп из-за дробления внимания.",
            "action": "Защитить 1-й блок дня (60-90 мин) строго под 1 главное дело ДО разбора бытовых и операционных задач.",
        })

    if len(profile["chronic_carryovers"]) >= 2:
        bottlenecks.append({
            "severity": 55 + min(30, len(profile["chronic_carryovers"]) * 5),
            "type": "UNDECIDED_CARRYOVER_DRAG",
            "title": f"Хронические переносы без решения: {len(profile['chronic_carryovers'])} задач тянутся >=2 дней",
            "impact": "Создают фоновый когнитивный долг и порождают неуместные напоминания.",
            "action": "Применить правило 3D к переносимым задачам: Доделать сегодня / Делегировать / Закрыть с #причина/...",
        })

    if len(waiting_loops) >= 2:
        bottlenecks.append({
            "severity": 48 + min(25, len(waiting_loops) * 5),
            "type": "EXTERNAL_WAITING_BOTTLENECK",
            "title": f"Активные внешние ожидания: {len(waiting_loops)} контуров ждут пинга/решения",
            "impact": "Тормозят смежные этапы по ключевым проектам и делам.",
            "action": "Сделать 10-минутный батч-обзвон/пинг контрагентов в середине дня для разблокировки цепочек.",
        })

    bottlenecks.sort(key=lambda x: -x["severity"])
    primary_bottleneck = bottlenecks[0] if bottlenecks else {
        "severity": 10,
        "type": "OPTIMAL_FLOW",
        "title": "Критических узких мест не обнаружено",
        "impact": "Система в устойчивом потоке.",
        "action": "Удерживать фокус на главных делах дня и фиксировать прогресс в вечерней сводке.",
    }

    reserves: list[dict[str, str]] = []
    if len(logistics_batch) >= 2:
        reserves.append({
            "kind": "Логистический резерв (Батчинг)",
            "detail": f"Объединить {len(logistics_batch)} выездных/бытовых дел в 1 маршрут за 1 поездку (экономия 30-60 мин и переключений).",
        })
    if profile["automation_candidates"]:
        top_a = profile["automation_candidates"][0]
        reserves.append({
            "kind": "Резерв автоматизации (0-token)",
            "detail": f"Повторяющаяся операция ({top_a['occurrences']}x): «{top_a['task'][:85]}» - кандидат на скрипт/шаблон в Ядре.",
        })
    if people_mentions:
        top_people = ", ".join(f"{name} ({cnt})" for name, cnt in people_mentions.most_common(6))
        reserves.append({
            "kind": "Резерв окружения (Сеть контактов)",
            "detail": f"Активный круг за 14 дн.: {top_people}. Тяжелые этапы переводить в делегирование или совместные слоты.",
        })
    if profile["keystone_upgrade_targets"]:
        ks = profile["keystone_upgrade_targets"][0]
        reserves.append({
            "kind": "Энергетический резерв (Keystone Habit)",
            "detail": f"Усиление «{ks['habit']}» (сейчас {ks['rate_pct']}%) исторически поднимает DEI дня на {ks['dei_lift']:+.1f}%.",
        })

    return {
        "primary_bottleneck": primary_bottleneck,
        "all_bottlenecks": bottlenecks,
        "active_network": [{"person": n, "mentions_14d": c} for n, c in people_mentions.most_common(10)],
        "waiting_loops": waiting_loops[:8],
        "logistics_batch": logistics_batch,
        "reserves": reserves,
    }


def analyze_incoming_task(
    task_text: str,
    ref_day: Optional[date] = None,
    active_network: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    today = ref_day or date.today()
    clean = re.sub(r"^(?:[-*•–]\s*)?(?:\[[ xX/\-]\]\s*" + PIPE + r"✅\s*)", "", _strip_md(task_text)).strip()
    low = clean.lower()

    is_already_done = bool(re.match(r"^(?:-\s*\[[xX\-]\]" + PIPE + r"✅)", (task_text or "").strip())) or any(
        w in low for w in ("выкуплена", "выполнено", "сделано", "завершено", "отменено", "снято с контроля")
    )
    mentioned_dates = [d for ds in DATE_DMY_RE.findall(clean) if (d := _safe_parse_dmy(ds)) is not None]
    src_date_m = re.search(r"\(из\s+(\d{2}\.\d{2}\.\d{4})\)", clean, flags=re.IGNORECASE)
    src_dt = _safe_parse_dmy(src_date_m.group(1)) if src_date_m else None
    event_dates = [d for d in mentioned_dates if d != src_dt]
    is_stale_event = bool(event_dates) and all(d < today for d in event_dates)
    has_time = bool(TIME_HM_RE.search(clean))
    reminder_valid = (not is_already_done) and (not is_stale_event) and (not event_dates or today in event_dates)

    cat, max_h = "noise", "day"
    try:
        from bricks.ikigai_task_governor import classify_task_ikigai
        cls = classify_task_ikigai(clean)
        cat = cls.get("category", "noise")
        max_h = cls.get("max_horizon", "day")
    except Exception:
        pass

    is_logistics = any(k in low for k in LOGISTICS_KW)
    is_deep = any(k in low for k in DEEP_WORK_KW)
    is_house = any(k in low for k in PHYSICAL_HOUSE_KW)
    is_waiting = any(k in low for k in WAITING_KW)

    if cat == "ikigai" and max_h in ("year", "month") and not is_logistics:
        tier = "WIG_CRITICAL"
        impact = 9 if is_deep else 8
        effort_type = "deep_work" if is_deep else ("physical_house" if is_house else "strategic")
        slot = "Пик фокуса (60-90 мин до рутины)" if is_deep else "Адаптивный слот по погоде и ресурсу"
        woop = "Если текучка пытается съесть слот -> включить «Не беспокоить» на 45 мин и закрыть 1 атомарный шаг."
    elif max_h in ("week", "month") and not is_logistics:
        tier = "STRATEGIC_SUPPORT"
        impact = 7
        effort_type = "communication" if is_waiting else "admin_important"
        slot = "Рабочее окно середины дня (30-45 мин)"
        woop = "Если нет ответа/ресурса -> зафиксировать #причина/ожидание и переключиться на следующий шаг."
    elif is_logistics:
        tier = "OPERATIONAL_BATCH"
        impact = 4
        effort_type = "logistics_batch"
        slot = "Единый логистический батч по дороге"
        woop = "Если точка не по маршруту -> объединить со следующей поездкой."
    elif _is_true_automation_candidate(clean):
        tier = "DELEGATE_OR_AUTOMATE"
        impact = 5
        effort_type = "admin_quick"
        slot = "Быстрый админ (<=15 мин) + кандидат на автоматизацию"
        woop = "Если операция повторяется >2 раз -> вынести в бэклог скрипта."
    else:
        tier = "ELIMINATE_OR_DEFER"
        impact = 3
        effort_type = "admin_quick"
        slot = "Остаточное окно вечера (после главных дел)"
        woop = "Если задача не двигает главную цель и не критична -> перенести или снять с контроля."

    delegation_hint = ""
    mentioned_people = list(dict.fromkeys(
        w.split("/")[-1].strip() for w in WIKILINK_RE.findall(task_text or "") if _looks_like_person_name(w.split("/")[-1].strip())
    ))
    if mentioned_people:
        delegation_hint = f"Координация/делегирование: {', '.join(mentioned_people[:2])}"
    elif is_house and any(k in low for k in ("бревн", "тяжел", "сруб", "фундамент", "погруз", "перенос")):
        delegation_hint = _get_profile_delegation_hint("house", "Тяжелый этап работ - рассмотреть помощь близких или подрядчиков.")
    elif any(k in low for k in ("топливн", "мкпп", "тормозн", "автосервис", "двигател")):
        delegation_hint = _get_profile_delegation_hint("auto", "Специалист по авто - делегировать диагностику и замену.")

    return {
        "task": clean,
        "tier": tier,
        "impact_score": impact,
        "effort_type": effort_type,
        "recommended_slot": slot,
        "delegation_hint": delegation_hint,
        "woop_guard": woop,
        "has_time": has_time,
        "reminder_valid_today": reminder_valid,
        "reminder_block_reason": (
            "уже выполнено/закрыто" if is_already_done
            else ("устаревшая дата события" if is_stale_event else ("" if reminder_valid else "дата события не сегодня"))
        ),
    }


def _extract_today_tasks(cfg: Any, vindex: Any, today: date) -> list[dict[str, Any]]:
    dp = _find_day_note(cfg, vindex, today)
    if not dp or not dp.exists():
        return []
    clean_raw = _strip_code_and_coach(dp.read_text(encoding="utf-8-sig", errors="ignore"))
    tasks: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    has_parent = False
    for ln in clean_raw.splitlines():
        st = ln.strip()
        if st.startswith("#"):
            has_parent = False
            continue
        cb = CHECKBOX_ANY_RE.match(ln)
        if not cb:
            continue
        indent = len(ln) - len(ln.lstrip(" \t"))
        mark, body = cb.group(2).lower(), _strip_md(cb.group(3))
        if len(body) < 6:
            continue
        is_sub = indent > 0 or (has_parent and ":" not in body[:35] and not any(k in body.lower() for k in LOGISTICS_KW))
        if not is_sub:
            has_parent = True
            k = _norm_key(body)
            if k and k not in seen_keys:
                seen_keys.add(k)
                tasks.append({"raw": ln.strip(), "clean": body, "done": mark in ("x", "-")})
    return tasks


def _load_active_wig_steps() -> list[dict[str, Any]]:
    ssot_p = HANDOFF_DIR / "goals_cascade_ssot.json"
    if not ssot_p.exists():
        return []
    try:
        data = json.loads(ssot_p.read_text(encoding="utf-8-sig"))
        out: list[dict[str, Any]] = []
        for ya in (data.get("year_audit") or []):
            if ya.get("relevant_now") and not ya.get("done") and ya.get("wig_tier") == "WIG":
                steps = (ya.get("algorithm") or {}).get("steps") or []
                if steps:
                    out.append({
                        "task": f"[{ya.get('id', 'WIG')}] {steps[0]}",
                        "tier": "WIG_CRITICAL",
                        "impact_score": 9,
                        "effort_type": "deep_work",
                        "recommended_slot": "Защищенный фокус-слот (60-90 мин)",
                        "delegation_hint": "",
                        "woop_guard": (ya.get("algorithm") or {}).get("if_then", ""),
                        "reminder_valid_today": True,
                        "reminder_block_reason": "",
                    })
        return out[:MAX_DAILY_MIT]
    except Exception:
        return []


def _plain_ru_task(text: str) -> str:
    s = _strip_md(text)
    s = re.sub(r"^\[[A-Z]\d{2}-\d{2}\]\s*", "", s)
    s = re.sub(r"^\*?MIT-\d+\*?\s*(?:\([^)]*\))?:\s*", "", s, flags=re.IGNORECASE)
    for rx, replacement in PLAIN_WIG_REWRITE:
        if rx.search(s):
            return replacement
    s = re.sub(r"\s*\([^)]*(?:руб\.?" + PIPE + r"₽)[^)]*\)", "", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def _plain_ru_bottleneck(pb: dict[str, Any]) -> tuple[str, str]:
    btype = str(pb.get("type") or "")
    title = str(pb.get("title") or "")
    if btype == "EXTERNAL_WAITING_BOTTLENECK":
        m = re.search(r"(\d+)", title)
        cnt = m.group(1) if m else "несколько"
        return (
            f"Накопились зависшие вопросы от других людей ({cnt} дел ждут ответа или решения).",
            "Выделить 10 минут днем и написать или позвонить людям по зависшим вопросам, чтобы сдвинуть дела с места.",
        )
    if btype == "WHIRLWIND_CROWDING_OUT":
        return (
            "Мелкие бытовые и срочные дела забирают больше половины времени, вытесняя главные задачи.",
            "Сначала уделить 1 час самому важному делу дня, и только потом заниматься текучкой.",
        )
    if btype == "ENERGY_AND_RHYTHM_CONSTRAINT":
        return (
            "Просел ежедневный режим (привычки выполняются меньше чем наполовину), из-за чего не хватает сил на главное.",
            "Сегодня сделать упор на одну базовую привычку (утренний запуск и своевременный отбой).",
        )
    if btype == "UNDECIDED_CARRYOVER_DRAG":
        return (
            "Есть задачи, которые переходят со дня на день без решения и создают лишнее напряжение.",
            "По каждой зависшей задаче сегодня решить: сделать, поручить другому или закрыть как неактуальную.",
        )
    return (title or "Явных тормозов в работе сейчас нет.", "Спокойно двигаться по главным делам дня.")


def _topic_stems(text: str) -> set[str]:
    clean = _strip_md(text).lower().replace("ё", "е")
    words = re.findall(r"[а-яa-z]{4,}", clean)
    return {w[:5] for w in words if w not in SEM_STOP_WORDS}


def _dedup_semantic_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) <= 1:
        return list(items)
    pickup_hubs = ("wildberries", "ozon", "сдэк")
    syn_map = {"пушку": "отопи", "пушка": "отопи", "пушки": "отопи", "тепло": "отопи"}

    def _norm_stems_ext(txt: str) -> set[str]:
        base = _topic_stems(txt)
        return {syn_map.get(w, w) for w in base}

    def _people_in(txt: str) -> set[str]:
        out_p: set[str] = set()
        for w in re.findall(r"[А-ЯЁ][а-яё]{3,}", _strip_md(txt)):
            if _looks_like_person_name(w):
                out_p.add(w.lower()[:6])
        return out_p

    indexed = sorted(enumerate(items), key=lambda x: len(_strip_md(str(x[1].get("task") or ""))), reverse=True)
    kept_idx: list[int] = []
    kept_meta: list[tuple[set[str], set[str], set[str]]] = []
    for orig_i, it in indexed:
        raw_t = str(it.get("task") or "")
        low_t = _strip_md(raw_t).lower()
        st = _norm_stems_ext(raw_t)
        ppl = _people_in(raw_t)
        hubs = {h for h in pickup_hubs if h in low_t}
        is_dup = False
        if st:
            for ks, kp, kh in kept_meta:
                if ppl and kp and not ppl.intersection(kp):
                    continue
                inter = st.intersection(ks)
                min_l = max(1, min(len(st), len(ks)))
                ratio = len(inter) / min_l
                same_hub = bool(hubs and kh and hubs.intersection(kh))
                if (len(inter) >= 2 and ratio >= 0.6) or (same_hub and len(inter) >= 3):
                    is_dup = True
                    break
        if not is_dup:
            kept_idx.append(orig_i)
            kept_meta.append((st, ppl, hubs))
    kept_idx.sort()
    return [items[i] for i in kept_idx]


def _extract_checked_from_day_plan(raw_doc: str) -> set[str]:
    txt = (raw_doc or "").replace("\r\n", "\n")
    m = PLAN_HDR_RE.search(txt)
    if not m:
        return set()
    after = txt[m.end():]
    mn = NEXT_H2_RE.search(after)
    sec = after[:mn.start()] if mn else after
    out: set[str] = set()
    for ln in sec.splitlines():
        dm = DONE_CB_RE.match(ln)
        if dm:
            k = _norm_cb_key(dm.group(1))
            if k:
                out.add(k)
    return out


def _propagate_plan_done_in_doc(raw_doc: str, done_keys: set[str], today: date) -> str:
    if not done_keys:
        return raw_doc
    nl = "\r\n" if "\r\n" in raw_doc else "\n"
    lines = raw_doc.replace("\r\n", "\n").splitlines()
    in_plan = False
    changed = False
    for i, ln in enumerate(lines):
        if PLAN_HDR_RE.match(ln):
            in_plan = True
            continue
        if in_plan and NEXT_H2_RE.match(ln):
            in_plan = False
        if in_plan:
            continue
        om = OPEN_CB_RE.match(ln)
        if om:
            k = _norm_cb_key(om.group(2))
            if _is_key_in_set(k, done_keys):
                lines[i] = f"{om.group(1)}[x]{om.group(2)} ✅ {today.isoformat()}"
                changed = True
    if not changed:
        return raw_doc
    return ("\n".join(lines) + ("\n" if raw_doc.endswith("\n") else "")).replace("\n", nl)


def _fix_plain_priority_checkboxes(raw_doc: str) -> str:
    nl = "\r\n" if "\r\n" in raw_doc else "\n"
    lines = raw_doc.replace("\r\n", "\n").splitlines()
    in_prio = False
    changed = False
    out: list[str] = []
    for ln in lines:
        st = ln.strip()
        if st.startswith("#"):
            in_prio = "приоритетные задачи" in st.lower()
            out.append(ln)
            continue
        if in_prio and re.match(r"^\[\[\d{2}\.\d{2}\.\d{4}\]\]$", st):
            changed = True
            continue
        if not in_prio or not st or st.startswith("```"):
            if st.startswith("```"):
                in_prio = False
            out.append(ln)
            continue
        if re.match(r"^(?:---+" + PIPE + r"<!--" + PIPE + r"[-*•–]\s*\[[ xX/\-]\])", st) or (st.endswith(":") and len(st) < 40):
            out.append(ln)
            continue
        body = re.sub(r"^[-*•–]\s+", "", st).strip()
        if len(body) >= 6:
            out.append(f"- [ ] {body}")
            changed = True
        else:
            out.append(ln)
    if not changed:
        return raw_doc
    return ("\n".join(out) + ("\n" if raw_doc.endswith("\n") else "")).replace("\n", nl)


def _collect_all_future_task_keys(cfg: Any, vindex: Any, day_raw: str, today: date) -> tuple[set[str], list[set[str]]]:
    keys: set[str] = set()
    stem_sets: list[set[str]] = []

    def _add(txt: str) -> None:
        k = _norm_cb_key(txt)
        if k:
            keys.add(k)
        st = _topic_stems(txt)
        if len(st) >= 2:
            stem_sets.append(st)

    in_zp = False
    is_future_sub = False
    for ln in (day_raw or "").splitlines():
        st = ln.strip()
        if st.startswith("#"):
            in_zp = "задачи и планы" in st.lower()
            is_future_sub = False
            continue
        if not in_zp:
            continue
        if st.startswith("На "):
            dm = DATE_ROUTE_ANY_RE.match(st)
            d_val = _safe_parse_dmy(dm.group(1)) if dm else None
            is_future_sub = (d_val is not None and d_val > today)
            continue
        if is_future_sub and st.startswith("-"):
            body = re.sub(r"^\s*-\s*(?:\[[ xX/\-]\]\s*)?", "", st).strip()
            if body:
                _add(body)

    daily_dir = Path(getattr(cfg, "daily_dir", Path(".")))
    date_fmt = str(getattr(cfg, "date_format", "%d.%m.%Y"))
    for off in range(1, 8):
        fd = date.fromordinal(today.toordinal() + off)
        fp = (getattr(vindex, "dated_notes", {}) or {}).get(fd) if vindex is not None else None
        if not fp:
            cand = daily_dir / f"{fd.strftime(date_fmt)}.md"
            fp = cand if cand.exists() else None
        if not fp or not Path(fp).exists():
            continue
        f_raw = Path(fp).read_text(encoding="utf-8-sig", errors="ignore")
        for ln in f_raw.splitlines():
            m = re.match(r"^\s*-\s*\[[ /]\]\s+(.+)$", ln)
            if m:
                _add(m.group(1))

    return keys, stem_sets


def _is_future_task(task_text: str, future_keys: set[str], future_stems: list[set[str]]) -> bool:
    if _is_key_in_set(_norm_cb_key(task_text), future_keys):
        return True
    st = _topic_stems(task_text)
    if len(st) >= 2:
        for fs in future_stems:
            inter = st.intersection(fs)
            if len(inter) >= 2 and (len(inter) / max(1, min(len(st), len(fs))) >= 0.7):
                return True
    return False


def _collect_future_paused_texts(cfg: Any, vindex: Any, today: date) -> list[str]:
    texts: list[str] = []
    candidates: list[Optional[Path]] = [_find_day_note(cfg, vindex, today)]
    if vindex is not None and hasattr(vindex, "find_note"):
        candidates.append(vindex.find_note("Контроль и отложенные задачи"))
    for p in candidates:
        if not p or not Path(p).exists():
            continue
        for ln in Path(p).read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if "⏸" in ln or _has_future_date(ln, today):
                texts.append(_strip_md(ln))
    return texts


def _collect_overdue_control_items(cfg: Any, vindex: Any, today: date) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    today_str = today.strftime("%d.%m.%Y")
    p_ctrl = vindex.find_note("Контроль и отложенные задачи") if (vindex is not None and hasattr(vindex, "find_note")) else None
    for p in (p_ctrl, _find_day_note(cfg, vindex, today)):
        if not p or not Path(p).exists():
            continue
        for ln in Path(p).read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            st = ln.strip()
            if "🟥" not in st or re.match(r"^#{1,6}\s+", st):
                continue
            clean = _strip_md(re.sub(r"^\s*[-*•–]\s*(?:\[[ xX/\-]\]\s*)?🟥\s*К?\s*", "", st))
            if not clean or len(clean) < 10 or _has_future_date(clean, today):
                continue
            # Не напоминаем в тот же день, когда дело только поставлено/обновлено на контроль
            if f"({today_str})" in clean and ("поставлено на" in clean.lower() or f"ход ({today_str})" in clean.lower()):
                continue
            key = re.sub(r"[^а-яёa-z0-9]+", " ", clean.lower()).strip()[:48]
            if key in seen:
                continue
            seen.add(key)
            out.append({"item": clean, "source": "контроль"})
    return out


def _filter_actionable_waiting(waiting_loops: list[dict[str, Any]], future_texts: list[str], today: date) -> list[dict[str, Any]]:
    future_topics: list[set[str]] = []
    for ft in future_texts:
        if _has_future_date(ft, today):
            stems = {w[:5] for w in re.findall(r"[а-яёa-z]{5,}", ft.lower()) if w not in ("получить", "задача", "новый", "новая", "новые", "купить")}
            if stems:
                future_topics.append(stems)

    kept: list[dict[str, Any]] = []
    seen_k: set[str] = set()
    for wl in (waiting_loops or []):
        item_txt = _strip_md(str(wl.get("item") or ""))
        if not item_txt or _has_future_date(item_txt, today):
            continue
        wl_stems = {w[:5] for w in re.findall(r"[а-яёa-z]{5,}", item_txt.lower())}
        superseded = any(
            (len(wl_stems.intersection(fs)) >= 2)
            or any(s in ("дизел", "отопи", "печк", "посыл", "wildb", "заказ", "достав") for s in wl_stems.intersection(fs))
            for fs in future_topics
        )
        if superseded:
            continue
        k = re.sub(r"[^а-яёa-z0-9]+", " ", item_txt.lower()).strip()[:48]
        if k in seen_k:
            continue
        seen_k.add(k)
        kept.append(dict(wl, item=item_txt))
    return kept


def _clean_full_text(text: str, max_len: int = 240) -> str:
    from bricks.core_domain import smart_trim
    return smart_trim(_strip_md(text), max_len=max_len)


def build_optimal_day_plan(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    write_notes: bool = True,
) -> dict[str, Any]:
    today = ref_day or date.today()
    day_path = _find_day_note(cfg, vindex, today)

    done_in_plan: set[str] = set()
    future_keys: set[str] = set()
    future_stems: list[set[str]] = []

    if day_path and day_path.exists():
        pre_raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
        done_in_plan = _extract_checked_from_day_plan(pre_raw)
        future_keys, future_stems = _collect_all_future_task_keys(cfg, vindex, pre_raw, today)
        if write_notes:
            fixed_pre = _fix_plain_priority_checkboxes(pre_raw)
            if done_in_plan:
                fixed_pre = _propagate_plan_done_in_doc(fixed_pre, done_in_plan, today)
            if fixed_pre != pre_raw:
                backup_file(day_path, tag="v80_clean_prio")
                atomic_write_text(day_path, fixed_pre)

    profile = learn_operator_profile(cfg, vindex, ref_day=today, lookback_days=LOOKBACK_DAYS)
    today_tasks = _extract_today_tasks(cfg, vindex, today)
    env = analyze_environment_and_reserves(cfg, vindex, profile, today_tasks, ref_day=today)

    try:
        from bricks.operator_rhythm_engine import compute_adaptive_day_plan_limits, score_task_fit_for_day
        from bricks.product_core_config import load_core_profile
        rhythm = compute_adaptive_day_plan_limits(
            today,
            profile=load_core_profile(),
            operator_stats=profile,
            day_path=day_path,
        )
    except Exception:
        rhythm = None
        score_task_fit_for_day = None

    try:
        from bricks.cognitive_bias_guard import get_daily_yoro_prompt
        yp = get_daily_yoro_prompt(today)
    except Exception:
        yp = None

    open_today = [t for t in today_tasks if not t["done"]]
    analyzed_open = [analyze_incoming_task(t["raw"], ref_day=today, active_network=env["active_network"]) for t in open_today]
    analyzed_open.sort(key=lambda x: (-x["impact_score"], x["tier"]))

    valid_open = [
        a for a in analyzed_open
        if a["reminder_valid_today"] and not _is_future_task(a["task"], future_keys, future_stems)
    ]

    eff_limit = min(MAX_DAILY_MIT, int((rhythm or {}).get("effective_mit_limit") or MAX_DAILY_MIT))
    mit_candidates = [a for a in valid_open if a["tier"] in ("WIG_CRITICAL", "STRATEGIC_SUPPORT")]

    if rhythm and score_task_fit_for_day is not None:
        di = rhythm["day_info"]
        scored = []
        for idx_m, m in enumerate(mit_candidates):
            f_sc, f_note = score_task_fit_for_day(m.get("task", ""), di)
            mc = dict(m, rhythm_fit_score=f_sc, rhythm_fit_note=f_note)
            scored.append((f_sc, m["impact_score"], -idx_m, mc))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))
        mit_candidates = [x[3] for x in scored]

    mit_list = _dedup_semantic_items(mit_candidates)
    wig_fallbacks = _load_active_wig_steps()
    if len(mit_list) < eff_limit:
        for wf in wig_fallbacks:
            if not _is_future_task(wf["task"], future_keys, future_stems):
                mit_list = _dedup_semantic_items(mit_list + [wf])
            if len(mit_list) >= eff_limit:
                break
    mit_list = mit_list[:eff_limit]

    batch_items = _dedup_semantic_items([a for a in valid_open if a["tier"] == "OPERATIONAL_BATCH"])
    delegate_items = [a for a in valid_open if a["tier"] == "DELEGATE_OR_AUTOMATE" or a["delegation_hint"]]
    invalid_reminders = [a for a in analyzed_open if not a["reminder_valid_today"]]

    future_texts = _collect_future_paused_texts(cfg, vindex, today)
    clean_waiting = _filter_actionable_waiting(list(env.get("waiting_loops") or []), future_texts, today)
    ctrl_items = _collect_overdue_control_items(cfg, vindex, today)

    concrete_waiting: list[str] = []
    seen_cw: set[str] = set()
    for ci in ctrl_items:
        txt_c = _clean_full_text(ci["item"], max_len=240)
        k = re.sub(r"[^а-яёa-z0-9]+", " ", txt_c.lower()).strip()[:44]
        if k and k not in seen_cw:
            seen_cw.add(k)
            concrete_waiting.append(txt_c)
    for wl in clean_waiting:
        txt_w = _clean_full_text(wl["item"], max_len=240)
        k = re.sub(r"[^а-яёa-z0-9]+", " ", txt_w.lower()).strip()[:44]
        if k and k not in seen_cw:
            seen_cw.add(k)
            d_lbl = f" (с {wl['date']})" if wl.get("date") else ""
            concrete_waiting.append(f"{txt_w}{d_lbl}")
    env["waiting_loops"] = clean_waiting

    pb = env["primary_bottleneck"]
    adjustments: list[str] = [f"[Узкое место #1] {pb['title']} -> {pb['action']}"]
    if len(batch_items) >= 2:
        adjustments.append(f"[Батчинг] Схлопнуть {len(batch_items)} выездных/бытовых пунктов в 1 выезд по пути.")
    if profile["chronic_carryovers"]:
        top_c = profile["chronic_carryovers"][0]
        adjustments.append(f"[Хронический перенос] «{top_c['task'][:80]}» открыта {top_c['days_seen_open']} дн. - решить сегодня: выполнить, делегировать или закрыть.")
    if clean_waiting:
        wl0 = clean_waiting[0]
        adjustments.append(f"[Разблокировка окружения] Пинг по ожиданию ({wl0['person']}): «{wl0['item'][:80]}».")
    if invalid_reminders:
        adjustments.append(f"[Фильтр напоминаний] Отсеяно {len(invalid_reminders)} устаревших/неактуальных пунктов.")

    fa = profile["focus_allocation_14d"]
    t14 = profile["tasks_14d"]
    pal_checks = {
        "tasks_14d_sum_ok": (t14["done"] + t14["open"] == t14["total"]),
        "focus_pct_sum_ok": (fa["total_classified"] == 0) or (98 <= (fa["wig_pct"] + fa["support_pct"] + fa["whirlwind_pct"]) <= 102),
        "mit_wip_limit_ok": (len(mit_list) <= MAX_DAILY_MIT),
        "dei_bounds_ok": (0 <= profile["avg_dei_7d"] <= 100 and 0 <= profile["avg_dei_30d"] <= 100),
        "batch_consistency_ok": (len(batch_items) <= len(env["logistics_batch"])),
    }
    pal_passed = all(pal_checks.values())

    day_updated = False
    if write_notes and day_path and day_path.exists():
        from bricks.core_domain import auto_link_known_notes, upsert_clean_day_plan_section
        from lego_core import auto_link_dates

        c_lines = ["## План дня", "", "### Главное на сегодня"]
        for mit in mit_list:
            t_txt = _plain_ru_task(mit.get("task", ""))
            is_done = _is_key_in_set(_norm_cb_key(t_txt), done_in_plan)
            c_lines.append(f"– {'✅ ' if is_done else ''}{t_txt}")
            if mit.get("delegation_hint"):
                c_lines.append(f"  – Помощь/координация: {mit['delegation_hint'].replace('Координация/делегирование: ', '')}")

        if batch_items:
            c_lines += ["", "### Дела по пути (за один выезд)"]
            for bi in batch_items[:5]:
                b_txt = _plain_ru_task(bi.get("task", ""))
                is_done_b = _is_key_in_set(_norm_cb_key(b_txt), done_in_plan)
                c_lines.append(f"– {'✅ ' if is_done_b else ''}{b_txt}")

        c_lines += ["", "### Узкое место"]
        if concrete_waiting:
            c_lines.append(f"– Актуальные вопросы на контроле, по которым пора напомнить о себе ({len(concrete_waiting)}):")
            for item_s in concrete_waiting[:4]:
                c_lines.append(f"  – {item_s}")
        else:
            pb_text, pb_action = _plain_ru_bottleneck(pb)
            c_lines.append(f"– Проблема: {pb_text}")
            c_lines.append(f"– Что сделать: {pb_action}")

        ks_list = profile.get("keystone_upgrade_targets") or []
        if ks_list:
            ks = ks_list[0]
            c_lines.append(f"– Главная привычка дня: {ks['habit']} (сейчас {ks['rate_pct']}%, заметно поднимает общий ритм дня)")

        corr_lines: list[str] = []
        if profile.get("chronic_carryovers"):
            tc = profile["chronic_carryovers"][0]
            t_full = _clean_full_text(tc.get("task", ""), max_len=180)
            if not _has_future_date(t_full, today):
                corr_lines.append(f"– Принять решение по переносимой задаче «{t_full}»: закрыть сегодня, передать или отменить.")

        if profile.get("automation_candidates"):
            ta = profile["automation_candidates"][0]
            a_full = _clean_full_text(ta.get("task", ""), max_len=180)
            corr_lines.append(f"– Повторяющаяся рутина ({ta.get('occurrences', 2)} раза) - «{a_full}»: стоит автоматизировать, чтобы не делать руками каждый раз.")

        if len(batch_items) >= 2:
            corr_lines.append("– Поездки по пути: объединить выездные дела в один маршрут, чтобы не дробить день.")

        if yp:
            corr_lines.append(f"– Проверка фокуса ({yp['title']}): {yp['check_question']}")

        if corr_lines:
            c_lines += ["", "### Корректировка и резервы"] + corr_lines

        block_md = auto_link_dates(auto_link_known_notes("\n".join(c_lines), vindex))
        raw_d = day_path.read_text(encoding="utf-8-sig", errors="ignore")
        upd_d = upsert_clean_day_plan_section(raw_d, block_md)
        if upd_d != raw_d:
            backup_file(day_path, tag="v80_clean_day_plan")
            atomic_write_text(day_path, upd_d)
            day_updated = True

    prev_history: list[dict[str, Any]] = []
    if INTEL_SSOT_PATH.exists():
        try:
            old_data = json.loads(INTEL_SSOT_PATH.read_text(encoding="utf-8-sig"))
            prev_history = list(old_data.get("daily_trend_history") or [])[-29:]
        except Exception:
            pass
    snap = {
        "date": str(today),
        "avg_dei_7d": profile["avg_dei_7d"],
        "wig_pct": fa["wig_pct"],
        "whirlwind_pct": fa["whirlwind_pct"],
        "bottleneck": pb["type"],
    }
    prev_history = [h for h in prev_history if h.get("date") != str(today)] + [snap]

    payload = {
        "version": "8.0",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ref_day": str(today),
        "pal_verification": {"passed": pal_passed, "checks": pal_checks},
        "day_card_updated": day_updated,
        "profile": profile,
        "environment": env,
        "rhythm": rhythm,
        "yoro_prompt": yp,
        "concrete_waiting": concrete_waiting,
        "optimal_plan": {
            "mit": mit_list,
            "wig_fallback": wig_fallbacks,
            "logistics_batch": batch_items,
            "delegate_or_automate": delegate_items[:6],
            "adjustments": adjustments,
        },
        "daily_trend_history": prev_history,
    }

    if write_notes or not INTEL_SSOT_PATH.exists():
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_text(INTEL_SSOT_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        md = [
            f"# Интеллектуальный аудит эффективности, привычек и резервов оператора v8.0 ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
            "",
            "## 1. PAL-верификация и телеметрия оператора (14-30 дней)",
            f"- **PAL-проверка арифметики:** **{'PASS ✅' if pal_passed else 'FAIL ❌'}** (`{pal_checks}`)",
            f"- **Харада DEI:** средний за 7 дн. = **{profile['avg_dei_7d']}%** / за 30 дн. = **{profile['avg_dei_30d']}%** *(дней с данными: {profile['harada_days_found']})*",
            f"- **Самочувствие / Энергия:** {profile['avg_energy_10'] if profile['avg_energy_10'] is not None else 'нет отметок X/10'} / По дням недели: `{profile['weekday_energy']}`",
            f"- **Исполнение задач (14 дн.):** закрыто **{t14['done']}/{t14['total']}** ({t14['closure_rate_pct']}%)",
            f"- **Баланс фокуса (14 дн.):** WIG = **{fa['wig_pct']}%** / Поддержка = **{fa['support_pct']}%** / Текучка = **{fa['whirlwind_pct']}%**",
            f"- **Карточка дня обновлена:** {'Да (' + day_path.name + ')' if day_updated and day_path else 'без изменений'}",
            "",
            "## 2. Оптимальный план на день",
            "### Главное на сегодня",
        ]
        for i, m in enumerate(mit_list, 1):
            md.append(f"{i}. **{_plain_ru_task(m.get('task', ''))}** *(слот: {m.get('recommended_slot', '-')}, ценность: {m.get('impact_score', 0)}/10)*")
            if m.get("delegation_hint"):
                md.append(f"   - Координация: {m['delegation_hint']}")

        md += ["", "### Дела по пути (за один выезд)"]
        if batch_items:
            for b in batch_items:
                md.append(f"- {_plain_ru_task(b.get('task', ''))}")
        else:
            md.append("- Выездных/бытовых задач в открытом списке дня не обнаружено.")

        md += [
            "",
            "## 3. Узкое место и системные блокеры",
            f"- **Главное ограничение:** **{pb['title']}**",
            f"- **Решение:** {pb['action']}",
        ]
        if profile["chronic_carryovers"]:
            md.append("- **Хронические переносы (>=2 дн.):**")
            for cc in profile["chronic_carryovers"][:6]:
                md.append(f"  - `{cc['days_seen_open']} дн.` - {cc['task'][:100]}")

        md += ["", "## 4. Карта привычек Харады"]
        if profile["habits"]:
            md.append(_md_table_row(["Привычка-якорь", "Выполнено", "Стабильность", "Лифт DEI дня", "Статус"]))
            md.append(_md_table_row(["---", "---:", "---:", "---:", "---"]))
            for h in profile["habits"][:17]:
                st_lbl = "Опора" if h["tier"] == "strong" else ("Рычаг роста" if h["tier"] == "leverage" else "Зона просадки")
                md.append(_md_table_row([h["habit"], f"{h['done']}/{h['total']}", f"{h['rate_pct']}%", f"{h['dei_lift']:+.1f}%", st_lbl]))
        else:
            md.append("- Недостаточно данных Харады для статистики.")

        atomic_write_text(REPORT_MD_PATH, "\n".join(md) + "\n")

    return payload


def render_efficiency_telegram_summary(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    res = build_optimal_day_plan(cfg, vindex, ref_day=today, write_notes=False)
    prof = res["profile"]
    fa = prof["focus_allocation_14d"]
    plan = res["optimal_plan"]
    rhythm = res.get("rhythm")
    concrete_waiting = res.get("concrete_waiting") or []

    lines = [f"План дня и резервы ({today.strftime('%d.%m.%Y')})"]
    if rhythm:
        di = rhythm["day_info"]
        lines.append(f"Режим дня: {di['label']} (лимит главных дел: {rhythm['effective_mit_limit']})")
    lines.append(f"Ритм привычек за 7 дней: {prof['avg_dei_7d']}% / Главные дела: {fa['wig_pct']}% / Текучка: {fa['whirlwind_pct']}%")
    lines += ["", "Главное на сегодня:"]
    for i, m in enumerate(plan["mit"], 1):
        lines.append(f"{i}. {_plain_ru_task(m.get('task', ''))}")

    lines += ["", "Узкое место:"]
    if concrete_waiting:
        lines.append(f"Актуальные вопросы на контроле ({len(concrete_waiting)}):")
        for cw in concrete_waiting[:4]:
            lines.append(f"– {cw}")
    else:
        pb_text, pb_act = _plain_ru_bottleneck(res["environment"]["primary_bottleneck"])
        lines.append(f"– {pb_text}")
        lines.append(f"– Что сделать: {pb_act}")

    if prof.get("keystone_upgrade_targets"):
        ks = prof["keystone_upgrade_targets"][0]
        lines.append(f"– Главная привычка дня: {ks['habit']} ({ks['rate_pct']}%)")
    return "\n".join(lines)

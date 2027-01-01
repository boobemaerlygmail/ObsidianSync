from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

# ==============================================================================
# DEDUP_CORE v2.0 (0-PII Single Dedup Authority — Аудит v4.0)
# Единый центр дедупликации для daily_writer, task_lifecycle,
# ikigai_task_governor, task_ssot_sync, reminder_engine и pro_quality_gate.
# Гарантии:
#   1. Отделение логистического каркаса (WB/Ozon/СДЭК/выкупить) от предмета объекта
#      -> два разных заказа на одном маркетплейсе НИКОГДА не склеиваются.
#   2. Полная защита русских фамилий/имён (все роды и падежи + профиль без PII в коде).
#   3. Защита антонимов состояния (новый vs отремонтированный/старый), сумм и времени (>20 мин).
#   4. Чистый парсер закрытых задач [x]/[-] без ложного захвата бейджей и code-блоков.
# ==============================================================================

PIPE = chr(124)


def _alt(parts: list[str]) -> str:
    return "(?:" + PIPE.join(parts) + ")"


WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TID_TAIL_RE = re.compile(r"[ \t]+\^t\d{2,5}\.?")
SRC_DATE_RE = re.compile(r"\s*\*?\(из\s+(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\)\*?", flags=re.IGNORECASE)
DONE_STAMP_RE = re.compile(r"\s*✅\s*\d{4}-\d{2}-\d{2}\.?")
MONEY_RE = re.compile(r"\b(\d[\d\s]{1,8}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.", "₽"]), flags=re.IGNORECASE)
TIME_HM_RE = re.compile(r"\b([01]?\d" + PIPE + r"2[0-3]):([0-5]\d)\b")
DATE_DMY_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
CHECKBOX_ANY_RE = re.compile(r"^([ \t]*[-*]\s+)\[([ xX/\-])\]\s+(.+)$")
WEEK_DONE_LINE_RE = re.compile(r"^[ \t]*✅\s+(.+)$")

GARBAGE_TASK_HEAD_RE = re.compile(
    r"^\s*(?:[-*•–]\s*)?(?:\[[ xX/\-]\]\s*)?(?:⏸️?\s*" + PIPE + r"🟥\s*К?\s*)?"
    + _alt([
        r"ход\s*\(",
        r"условие\s*\(",
        r"причина\s*\(",
        r"отложено\s+на\s+паузу\b",
        r"поставлено\s+на\s+контроль\b",
        r"последние\s+действия\s+совершались\b",
        r"добавлено\s+вручную\b",
        r"не\s+выполнено\s+\[\[",
        r"снято\s+с\s+контроля\b",
        r"перенесено\s+на\s+\[\[",
    ]),
    flags=re.IGNORECASE,
)

# Строго завершающие факты (без «начал работу», «обещала решить», «смотрит статус»)
STRICT_DONE_EVIDENCE_RE = re.compile(
    r"\b" + _alt([
        r"выполнен[аоы]?\b",
        r"сделан[аоы]?\b",
        r"завершен[аоы]?\b",
        r"установлен[аоы]?\b",
        r"устранен[аоы]?\b",
        r"закрыт[аоы]?\b",
        r"отменен[аоы]?\b",
        r"вопрос\s+закрыт\b",
        r"выбор\s+другого\s+решени",
        r"принято\s+решени[ея]\s+не\s+",
    ]),
    flags=re.IGNORECASE,
)

CONDITIONAL_PAUSE_RE = re.compile(
    _alt([
        r"при\s+изменении\s+решени",
        r"после\s+праздник",
        r"выход\s+на\s+работу\s+после\s+праздник",
        r"при\s+потеплени",
        r"до\s+готовности\s+услови",
        r"после\s+выдержки\s+паузы",
        r"при\s+подтвержден",
    ]),
    flags=re.IGNORECASE,
)

ACTION_TRIGGER_DATE_RE = re.compile(
    r"\b" + _alt(["после", "до", "на", "с", "к"]) + r"\s+(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?",
    flags=re.IGNORECASE,
)

# Полная морфология русских фамилий (мужские и женские, все основные падежи)
SURNAME_FULL_RE = re.compile(
    r"^[А-ЯЁ][а-яё]{3,}" + _alt([
        "ов", "ова", "ову", "овым", "овой", "ове",
        "ев", "ева", "еву", "евым", "евой", "еве",
        "ин", "ина", "ину", "иным", "иной", "ине",
        "ын", "ына", "ыну", "ыным", "ыной",
        "ский", "ская", "ского", "ской", "скому", "ским",
        "цкий", "цкая", "цкого", "цкой", "цкому", "цким",
        "юк", "юка", "юку", "юком", "юке",
        "ук", "ука", "уку", "уком", "уке",
        "енко", "ко", "их", "ых", "ич", "ича", "ичу", "ичем",
    ]) + r"$"
)

NON_PERSON_CAP_WORDS = {
    "нового", "новым", "новому", "новой", "новый", "новая", "новые",
    "половины", "машины", "машина", "основной", "тепловой", "дизельной", "дизельный",
    "подарочной", "остальной", "квартиры", "рабочей", "третьей", "второй", "первой",
    "прошлой", "текущей", "ближайшей", "россия", "россии", "урал", "север", "юг",
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря", "понедельник", "вторник", "среда",
    "четверг", "пятница", "суббота", "воскресенье", "госуслуг", "верховного",
    "сбер", "сбербанк", "тинькофф", "яндекс", "почта", "архитектор", "финансовый",
    "правовые", "потребности", "требуется", "академия", "метрики", "квитанции",
    "веранда", "веранды", "подвал", "подвале", "отопитель", "аккумулятор", "стандарт",
    "контроль", "упражнения", "подарки", "заказы", "субсидии", "субсидия", "долг", "долги",
    "вопрос", "вопросы", "договор", "документы", "инструкции", "система", "проект",
}

GENERIC_STOP_WORDS = {
    "сегодня", "завтра", "утром", "вечером", "днем", "около", "после", "перед",
    "через", "чтобы", "также", "будет", "нужно", "надо", "очень", "просто",
    "только", "возможно", "своего", "свои", "своих", "задача", "задачи", "план",
    "сделать", "выполнить", "проверить", "решить", "вопрос", "имени",
}

LOGISTICS_BOILERPLATE = {
    "wildberries", "ozon", "сдэк", "заех", "пункт", "выдач", "выкуп",
    "получ", "забр", "забер", "дорог", "домой", "товар", "поступ", "заказ",
    "посылк", "отделен", "магазин",
}

HUB_TOKENS = ("wildberries", "ozon", "сдэк")

NEW_STATE_RE = re.compile(r"\b" + _alt([r"нов\w*", r"приобрест\w*", r"подобрат\w*", r"купит\w*"]) + r"\b", flags=re.IGNORECASE)
REPAIRED_STATE_RE = re.compile(r"\b" + _alt([r"отремонтирован\w*", r"после\s+ремонт\w*", r"из\s+ремонт\w*", r"стар\w*", r"сломан\w*"]) + r"\b", flags=re.IGNORECASE)

SYN_PREFIX_MAP = (
    ("пушк", "отопител"),
    ("печк", "отопител"),
    ("обогрев", "отопител"),
    ("отопител", "отопител"),
    ("засол", "капуст"),
)

SKIP_DONE_HEADING_RE = re.compile(
    _alt([
        r"план\s+дня\b", r"оптимальный\s+план\s+дня", r"каскад\s+целей",
        r"сквозная\s+проверка", r"сводка\s+изменений", r"уведомления\s+обработки",
    ]),
    flags=re.IGNORECASE,
)

_PROFILE_PEOPLE_CACHE: Optional[tuple[set[str], set[str]]] = None


def _get_profile_entity_sets() -> tuple[set[str], set[str]]:
    global _PROFILE_PEOPLE_CACHE
    if _PROFILE_PEOPLE_CACHE is not None:
        return _PROFILE_PEOPLE_CACHE
    known_people: set[str] = set()
    non_people: set[str] = set(NON_PERSON_CAP_WORDS)
    try:
        from bricks.product_core_config import load_core_profile
        cal = (load_core_profile().get("calibration") or {})
        for s in (cal.get("known_people_stems") or []):
            sv = str(s).strip().lower().replace("ё", "е")
            if len(sv) >= 3:
                known_people.add(sv)
        for npw in (cal.get("non_person_wikilinks") or []) + (cal.get("system_wikilinks_exclude") or []):
            nv = str(npw).strip().lower().replace("ё", "е")
            if nv:
                non_people.add(nv)
    except Exception:
        pass
    _PROFILE_PEOPLE_CACHE = (known_people, non_people)
    return _PROFILE_PEOPLE_CACHE


def safe_parse_dmy(date_str: str) -> Optional[date]:
    try:
        return datetime.strptime((date_str or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def strip_md_plain(text: str) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(1).split(PIPE)[-1].strip(), text or "")
    s = TID_TAIL_RE.sub("", s)
    s = SRC_DATE_RE.sub("", s)
    s = DONE_STAMP_RE.sub("", s)
    s = re.sub(r"^\s*(?:[-*•–]\s*)?(?:\[[ xX/\-]\]\s*)?(?:⏸️?\s*" + PIPE + r"🟥\s*К?\s*" + PIPE + r"✅\s*)*", "", s)
    s = re.sub(r"[*_`~]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def simple_ru_stem(word: str) -> str:
    w = (word or "").lower().replace("ё", "е")
    if len(w) <= 3:
        return w
    for suf in (
        "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими",
        "овать", "евать", "аться", "яться", "иться", "еться",
        "ться", "вать", "ить", "ать", "ять", "еть", "уть",
        "иям", "иях", "ией", "ием", "ою", "ею",
        "ом", "ем", "ам", "ям", "ах", "ях", "ов", "ев", "ей", "ой", "ий", "ый",
        "ую", "юю", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ым", "им",
        "а", "я", "у", "ю", "е", "и", "ы", "о", "ь",
    ):
        if w.endswith(suf) and (len(w) - len(suf)) >= 3:
            w = w[: -len(suf)]
            break
    for pref, canon in SYN_PREFIX_MAP:
        if w.startswith(pref):
            return canon
    return w


def canonical_exact_key(text: str) -> str:
    s = strip_md_plain(text).lower().replace("ё", "е")
    s = re.sub(r"^[^:]{2,40}:\s+", "", s)
    s = re.sub(r"#причина/\S+", "", s)
    s = re.sub(r"[^а-яa-z0-9]+", " ", s).strip()
    return s[:72]


def is_garbage_task_line(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return True
    if GARBAGE_TASK_HEAD_RE.match(raw):
        return True
    plain = strip_md_plain(raw)
    if GARBAGE_TASK_HEAD_RE.match(plain):
        return True
    no_dates = DATE_DMY_RE.sub("", plain)
    words = re.findall(r"[а-яёa-z]{3,}", no_dates.lower())
    return len(words) < 2


def has_strict_done_evidence(text: str) -> bool:
    return bool(STRICT_DONE_EVIDENCE_RE.search(strip_md_plain(text)))


def extract_people_stems(text: str) -> set[str]:
    known_people, non_people = _get_profile_entity_sets()
    body = re.sub(r"^[^:]{2,40}:\s+", "", strip_md_plain(text))
    found: set[str] = set()

    for w in re.findall(r"[А-ЯЁ][а-яё]{3,}", body):
        wl = w.lower().replace("ё", "е")
        if wl in non_people:
            continue
        if any(wl.startswith(np) for np in non_people if len(np) >= 5):
            continue
        matched_known = next((kp for kp in known_people if wl.startswith(kp)), None)
        if matched_known:
            found.add(matched_known[:7])
            continue
        if SURNAME_FULL_RE.match(w):
            # Нормализуем мужские/женские формы фамилии к общей основе до 7 символов
            base = re.sub(r"(?:овой|овым|ова|ову|ове|евой|евым|ева|еву|еве|иной|иным|ина|ину|ине|юка|юку|юком|ука|уку|уком|а|у|е)$", "", wl)
            found.add((base if len(base) >= 4 else wl)[:7])
    return found


def extract_semantic_signature(text: str) -> dict[str, Any]:
    clean = strip_md_plain(text)
    body = re.sub(r"^[^:]{2,40}:\s+", "", clean)
    low = body.lower().replace("ё", "е")

    people = extract_people_stems(clean)

    money: set[int] = set()
    for ms in MONEY_RE.findall(body):
        d = re.sub(r"[^\d.,]", "", ms).replace(",", ".")
        try:
            money.add(round(float(d)))
        except ValueError:
            pass

    times = [int(h) * 60 + int(m) for h, m in TIME_HM_RE.findall(body)]
    hubs = {h for h in HUB_TOKENS if h in low}
    state_mods: set[str] = set()
    if NEW_STATE_RE.search(low):
        state_mods.add("new")
    if REPAIRED_STATE_RE.search(low):
        state_mods.add("repaired")

    all_stems: set[str] = set()
    object_stems: set[str] = set()
    for w in re.findall(r"[а-яa-z0-9]{4,}", low):
        if w.isdigit() or w in GENERIC_STOP_WORDS:
            continue
        if any(w.startswith(ps) for ps in people if len(ps) >= 4):
            continue
        st = simple_ru_stem(w)
        if len(st) < 3 or st in GENERIC_STOP_WORDS:
            continue
        all_stems.add(st)
        if st not in LOGISTICS_BOILERPLATE and w not in LOGISTICS_BOILERPLATE:
            object_stems.add(st)

    return {
        "exact": canonical_exact_key(clean),
        "people": people,
        "money": money,
        "times": times,
        "hubs": hubs,
        "state_mods": state_mods,
        "all_stems": all_stems,
        "object_stems": object_stems,
    }


def _has_hard_conflict(sig_a: dict[str, Any], sig_b: dict[str, Any], strict_people: bool, strict_money: bool) -> bool:
    if strict_people and sig_a["people"] and sig_b["people"]:
        if not sig_a["people"].intersection(sig_b["people"]):
            return True
    if strict_money and sig_a["money"] and sig_b["money"]:
        if not sig_a["money"].intersection(sig_b["money"]):
            return True
    if sig_a["times"] and sig_b["times"]:
        if min(abs(x - y) for x in sig_a["times"] for y in sig_b["times"]) > 20:
            return True
    if sig_a["hubs"] and sig_b["hubs"] and not sig_a["hubs"].intersection(sig_b["hubs"]):
        return True
    # Защита: «новый» (покупка) и «отремонтированный/старый» (ремонт) никогда не сливаются
    ma, mb = sig_a["state_mods"], sig_b["state_mods"]
    if ("new" in ma and "repaired" in mb and "repaired" not in ma) or ("repaired" in ma and "new" in mb and "new" not in ma):
        return True
    return False


def are_tasks_duplicate(
    text_a: str,
    text_b: str,
    strict_money: bool = True,
    strict_people: bool = True,
    extra_context_a: str = "",
) -> tuple[bool, str]:
    sig_a = extract_semantic_signature(text_a)
    sig_b = extract_semantic_signature(text_b)

    if sig_a["exact"] and sig_b["exact"]:
        if sig_a["exact"] == sig_b["exact"]:
            return True, "exact"
        if len(sig_a["exact"]) >= 18 and len(sig_b["exact"]) >= 18:
            if sig_a["exact"] in sig_b["exact"] or sig_b["exact"] in sig_a["exact"]:
                if not _has_hard_conflict(sig_a, sig_b, strict_people, strict_money):
                    return True, "exact_substr"

    if _has_hard_conflict(sig_a, sig_b, strict_people, strict_money):
        return False, ""

    # Подтягиваем только маркетплейс и суммы из подстроки Ход/Условие (для защиты разных цен!)
    hubs_a = set(sig_a["hubs"])
    money_a_ext = set(sig_a["money"])
    if extra_context_a:
        ext_sig = extract_semantic_signature(extra_context_a)
        hubs_a.update(ext_sig["hubs"])
        money_a_ext.update(ext_sig["money"])
        if strict_money and money_a_ext and sig_b["money"] and not money_a_ext.intersection(sig_b["money"]):
            return False, ""

    obj_a = sig_a["object_stems"]
    obj_b = sig_b["object_stems"]
    obj_inter = obj_a.intersection(obj_b)
    same_hub = bool(hubs_a and sig_b["hubs"] and hubs_a.intersection(sig_b["hubs"]))

    # Кейс маркетплейсов (WB/Ozon/СДЭК): ОБЯЗАТЕЛЬНО совпадение предметного объекта!
    # Если одна из задач без предмета («поступивший товар»), при наличии у неё отдельной цены (напр. 2 372 руб.)
    # без подтверждения той же цены в другой задаче НЕ сливаем (No-Loss!).
    if same_hub:
        if obj_a and obj_b:
            if len(obj_inter) >= 1 and ("отопител" in obj_inter or len(obj_inter) >= 2):
                return True, f"same_hub_obj({','.join(sorted(obj_inter)[:3])})"
            return False, ""
        # Одна задача без предметного объекта («поступивший товар»): сливаем ТОЛЬКО если нет неподтверждённой цены
        if money_a_ext and not sig_b["money"]:
            return False, ""
        if sig_b["money"] and not money_a_ext:
            return False, ""
        return False, ""

    if not obj_a or not obj_b:
        return False, ""

    min_obj = max(1, min(len(obj_a), len(obj_b)))
    if len(obj_inter) >= 3 and (len(obj_inter) / min_obj) >= 0.55:
        return True, f"semantic({','.join(sorted(obj_inter)[:3])})"
    if min_obj == 2 and len(obj_inter) == 2 and len(obj_a) <= 4 and len(obj_b) <= 5:
        return True, f"semantic2({','.join(sorted(obj_inter))})"
    return False, ""


def are_blocks_duplicate(
    blk_a: list[str],
    blk_b: list[str],
    same_category: bool = True,
) -> tuple[bool, str]:
    """Единое блочное сравнение (заголовок + подшаги) для daily_writer и pro_quality_gate."""
    if not blk_a or not blk_b:
        return False, ""
    head_a, head_b = blk_a[0], blk_b[0]
    full_a = " ".join(blk_a)
    full_b = " ".join(blk_b)

    sig_full_a = extract_semantic_signature(full_a)
    sig_full_b = extract_semantic_signature(full_b)
    if _has_hard_conflict(sig_full_a, sig_full_b, strict_people=True, strict_money=True):
        return False, ""

    ok_h, kind_h = are_tasks_duplicate(head_a, head_b, strict_money=True, strict_people=True)
    if ok_h:
        return True, kind_h

    if same_category:
        ha_obj = extract_semantic_signature(head_a)["object_stems"]
        hb_obj = extract_semantic_signature(head_b)["object_stems"]
        for sub_b in blk_b[1:]:
            sb_obj = extract_semantic_signature(sub_b)["object_stems"]
            if ha_obj and sb_obj:
                inter = ha_obj.intersection(sb_obj)
                if len(inter) >= 2 and (len(inter) / max(1, min(len(ha_obj), len(sb_obj)))) >= 0.50:
                    return True, f"head_vs_sub({','.join(sorted(inter)[:3])})"
        for sub_a in blk_a[1:]:
            sa_obj = extract_semantic_signature(sub_a)["object_stems"]
            if hb_obj and sa_obj:
                inter = hb_obj.intersection(sa_obj)
                if len(inter) >= 2 and (len(inter) / max(1, min(len(hb_obj), len(sa_obj)))) >= 0.50:
                    return True, f"sub_vs_head({','.join(sorted(inter)[:3])})"
    return False, ""


def collect_done_tasks_from_dirs(
    daily_dir: Optional[Path],
    goals_dir: Optional[Path] = None,
    ref_day: Optional[date] = None,
    lookback_days: int = 30,
    date_format: str = "%d.%m.%Y",
) -> list[str]:
    """Чистый сбор ТОЛЬКО реально выполненных/отменённых задач [x]/[-] за период (0 кода, 0 бейджей)."""
    today = ref_day or date.today()
    done_list: list[str] = []
    files_to_scan: list[Path] = []

    if daily_dir and Path(daily_dir).exists():
        for off in range(lookback_days + 1):
            d = today - timedelta(days=off)
            cand = Path(daily_dir) / f"{d.strftime(date_format)}.md"
            if cand.exists():
                files_to_scan.append(cand)

    if goals_dir and Path(goals_dir).exists():
        mon = today - timedelta(days=today.weekday())
        for w_off in (0, 7):
            wm = mon - timedelta(days=w_off)
            ws = wm + timedelta(days=6)
            w_cand = Path(goals_dir) / f"неделя с {wm.strftime(date_format)} по {ws.strftime(date_format)}.md"
            if w_cand.exists():
                files_to_scan.append(w_cand)

    for fp in files_to_scan:
        try:
            lines = fp.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except OSError:
            continue
        in_code = False
        in_auto = False
        skip_sec = False
        for ln in lines:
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
                skip_sec = bool(SKIP_DONE_HEADING_RE.search(st))
                continue
            if skip_sec:
                continue
            m_cb = CHECKBOX_ANY_RE.match(ln)
            if m_cb and m_cb.group(2).lower() in ("x", "-"):
                body = strip_md_plain(m_cb.group(3))
                if len(body) >= 8:
                    done_list.append(body)
                continue
            m_wk = WEEK_DONE_LINE_RE.match(ln)
            if m_wk:
                body = strip_md_plain(m_wk.group(1))
                if len(body) >= 12 and not body.lower().startswith(("все задачи", "курс икигай", "в норме")):
                    done_list.append(body)
    return done_list


def find_future_trigger_date(text: str, ref_day: date) -> Optional[date]:
    future_dates: list[date] = []
    for ds in DATE_DMY_RE.findall(text or ""):
        dv = safe_parse_dmy(ds)
        if dv is not None and dv > ref_day:
            future_dates.append(dv)
    return min(future_dates) if future_dates else None


def find_action_trigger_dates(text: str) -> list[date]:
    out: list[date] = []
    for m in ACTION_TRIGGER_DATE_RE.finditer(text or ""):
        dv = safe_parse_dmy(m.group(1))
        if dv is not None:
            out.append(dv)
    return out


def is_conditional_pause(text: str) -> bool:
    return bool(CONDITIONAL_PAUSE_RE.search(strip_md_plain(text)))
FIN_MIRROR_STOP_WORDS = {
    "руб", "наличные", "наличными", "карта", "карту", "перевод", "покупка",
    "оплата", "расход", "доход", "прочее", "движение", "средств",
    "повседневные", "траты", "активный", "пассивный",
}
FIN_MIRROR_EXEMPT_WORDS = ("возврат", "вернул", "отмен", "компенсац")


def is_fin_mirror_duplicate(
    dir_a: str,
    amt_minor_a: int,
    text_a: str,
    dir_b: str,
    amt_minor_b: int,
    text_b: str,
) -> bool:
    """Единое SSOT-правило детекции зеркального дубля (+X и -X одного события в один день).
    Используется одновременно в finance_ssot_engine.py и pro_quality_gate.py."""
    if dir_a == dir_b:
        return False
    if abs(int(amt_minor_a) - int(amt_minor_b)) > 200:
        return False

    # Защита разных контрагентов (напр. поступление от А и передача Б в один день)
    pa = extract_people_stems(text_a)
    pb = extract_people_stems(text_b)
    if pa and pb and not pa.intersection(pb):
        return False

    plain_a = strip_md_plain(text_a).lower().replace("ё", "е")
    plain_b = strip_md_plain(text_b).lower().replace("ё", "е")
    if any(w in (plain_a + " " + plain_b) for w in FIN_MIRROR_EXEMPT_WORDS):
        return False

    tok_a = {simple_ru_stem(w) for w in re.findall(r"[а-яa-z]{4,}", plain_a) if w not in FIN_MIRROR_STOP_WORDS}
    tok_b = {simple_ru_stem(w) for w in re.findall(r"[а-яa-z]{4,}", plain_b) if w not in FIN_MIRROR_STOP_WORDS}
    return bool(tok_a and tok_b and tok_a.intersection(tok_b))

# ==============================================================================
# UNIQUE_H2_GUARD v1.1 (0-PII, ПВК-6 верифицированный стандарт уникальности ##)
# Используется в lego_core.atomic_write_text, system_pipeline и pro_quality_gate.
# ==============================================================================

_H2_LINE_RE = re.compile(r"^##[ \t]+(.+)$")
_H2_WIKILINK_RE = re.compile(r"\[\[([^\]" + PIPE + r"]+)(?:" + re.escape(PIPE) + r"([^\]]+))?\]\]")
_H2_TAIL_META_RE = re.compile(
    r"\s*" + _alt([
        r"\(\s*" + _alt(["обновлено", "обновлена", "на"]) + r"\b[^)]*\)",
        r"\[\s*ssot[^\]]*\]",
    ]),
    flags=re.IGNORECASE,
)
_HTML_START_MARKER_RE = re.compile(r"^<!--\s*([A-Z0-9_]+?)_START([A-Z0-9_]*)\s*-->$")
_HTML_END_MARKER_RE = re.compile(r"^<!--\s*([A-Z0-9_]+?)_END([A-Z0-9_]*)\s*-->$")
_FM_SPLIT_RE = re.compile(r"^---\r?\n.*?\r?\n---(?:\r?\n|$)", flags=re.DOTALL)

SINGLETON_H2_PREFIXES = (
    "аналитический дашборд",
    "дашборд стратегии",
    "целевой размер подушки",
    "помесячные и годовые итоги",
    "сводка по месяцам",
    "первичный реестр операций",
    "реестр операций по датам",
    "активы обязательства и страхование",
    "приоритетные задачи",
    "невыполненные задачи",
    "незавершенные задачи",
    "журнал результатов дня",
    "сводка изменений за день",
    "итоги и мысли",
    "вектор к целям",
    "ключевые инсайты",
    "план дня",
    "оптимальный план дня",
    "уведомления обработки",
    "контроль",
    "к контроль",
    "отложенные задачи",
    "снято с контроля",
    "регламент то по пробегу",
    "ближайшие работы и рекомендации",
    "каскад целей",
    "сквозная проверка целей",
    "сквозная динамика целей",
    "задачи и планы",
    "задачи недели",
    "задачи месяца",
    "исчерпывающий ответ",
)


def canonical_h2_key(heading_line: str) -> str:
    """Нормализует заголовок ## (сохраняя значимые числа и годы, снимая мета-хвосты дат и эмодзи)."""
    m = _H2_LINE_RE.match((heading_line or "").strip())
    raw = m.group(1).strip() if m else (heading_line or "").lstrip("#").strip()
    s = _H2_WIKILINK_RE.sub(lambda mm: (mm.group(2) or mm.group(1) or "").strip(), raw)
    s = _H2_TAIL_META_RE.sub("", s)
    s = s.lower().replace("ё", "е")
    s = re.sub(r"[^а-яa-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _is_singleton_h2_key(h2_key: str) -> bool:
    return any(h2_key == pref or h2_key.startswith(pref + " ") for pref in SINGLETON_H2_PREFIXES)


def _split_fm_local(text: str) -> tuple[str, str]:
    stripped = (text or "").lstrip("\ufeff")
    if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
        m = _FM_SPLIT_RE.match(stripped)
        if m:
            return stripped[: m.end()], stripped[m.end() :]
    return "", stripped


def _parse_h2_sections(body_lf: str) -> tuple[list[str], list[dict[str, Any]]]:
    lines = body_lf.splitlines()
    preamble: list[str] = []
    sections: list[dict[str, Any]] = []
    in_code = False

    for ln in lines:
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            if sections:
                sections[-1]["body"].append(ln)
            else:
                preamble.append(ln)
            continue

        if not in_code and _H2_LINE_RE.match(ln):
            lead_markers: list[str] = []
            prev_buf = sections[-1]["body"] if sections else preamble
            while prev_buf and _HTML_START_MARKER_RE.match(prev_buf[-1].strip()):
                lead_markers.insert(0, prev_buf.pop())

            sections.append({
                "lead_markers": lead_markers,
                "heading": ln,
                "key": canonical_h2_key(ln),
                "body": [],
            })
            continue

        if sections:
            sections[-1]["body"].append(ln)
        else:
            preamble.append(ln)

    return preamble, sections


def find_duplicate_h2_headings(md_text: str) -> list[str]:
    """Возвращает список канонических ключей дублирующихся секций ## вне блоков кода."""
    if not md_text or "## " not in md_text:
        return []
    _, body = _split_fm_local(md_text)
    _, sections = _parse_h2_sections(body.replace("\r\n", "\n"))
    counts: dict[str, int] = {}
    order: list[str] = []
    for sec in sections:
        k = sec["key"]
        if not k:
            continue
        if k not in counts:
            order.append(k)
        counts[k] = counts.get(k, 0) + 1
    return [k for k in order if counts[k] > 1]


def _section_meaningful_len(sec: dict[str, Any]) -> int:
    return sum(
        len(ln.strip())
        for ln in sec["body"]
        if ln.strip() and not _HTML_END_MARKER_RE.match(ln.strip()) and not _HTML_START_MARKER_RE.match(ln.strip())
    )


def _extract_unmatched_markers(sec: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Находит непарные внешние HTML-маркеры START и END внутри секции."""
    open_starts: list[tuple[tuple[str, str], str]] = []
    unmatched_ends: list[str] = []
    for ln in sec["lead_markers"] + sec["body"]:
        st = ln.strip()
        ms = _HTML_START_MARKER_RE.match(st)
        if ms:
            open_starts.append(((ms.group(1), ms.group(2)), ln))
            continue
        me = _HTML_END_MARKER_RE.match(st)
        if me:
            tag = (me.group(1), me.group(2))
            matched_pos = next((i for i in range(len(open_starts) - 1, -1, -1) if open_starts[i][0] == tag), None)
            if matched_pos is not None:
                open_starts.pop(matched_pos)
            else:
                unmatched_ends.append(ln)
    return [ln for _, ln in open_starts], unmatched_ends


def _has_own_paired_markers(sec: dict[str, Any]) -> bool:
    """True если секция сама открывает и закрывает свой HTML-маркер."""
    if not sec["lead_markers"]:
        return False
    lead_tags = set()
    for lm in sec["lead_markers"]:
        ms = _HTML_START_MARKER_RE.match(lm.strip())
        if ms:
            lead_tags.add((ms.group(1), ms.group(2)))
    for bl in sec["body"]:
        me = _HTML_END_MARKER_RE.match(bl.strip())
        if me and (me.group(1), me.group(2)) in lead_tags:
            return True
    return False


def deduplicate_markdown_h2_sections(md_text: str) -> tuple[str, list[str]]:
    """Детерминированно и идемпотентно (F(F(x))==F(x)) устраняет дублирующиеся секции ##:
      - строгое разбиение {winner_idx} и losers = [i for i in idxs if i != winner_idx] -> |kept| == 1;
      - для одиночных секций: приоритет (непустое тело, собственный парный маркер, самая свежая копия);
      - для пользовательских секций: 100% No-Loss объединение уникальных строк в первую копию;
      - непарные внешние HTML-маркеры из удаляемых дублей сохраняются на своих местах."""
    if not md_text or "## " not in md_text:
        return md_text, []

    nl = "\r\n" if "\r\n" in md_text else "\n"
    has_bom = md_text.startswith("\ufeff")
    has_trailing_nl = md_text.endswith(("\n", "\r\n"))

    fm, body = _split_fm_local(md_text)
    preamble, sections = _parse_h2_sections(body.replace("\r\n", "\n"))

    by_key: dict[str, list[int]] = {}
    for idx, sec in enumerate(sections):
        k = sec["key"]
        if k:
            by_key.setdefault(k, []).append(idx)

    dup_keys = [k for k, idxs in by_key.items() if len(idxs) > 1]
    if not dup_keys:
        return md_text, []

    drop_indices: set[int] = set()
    merged_bodies: dict[int, list[str]] = {}

    for k in dup_keys:
        idxs = by_key[k]
        if _is_singleton_h2_key(k):
            best_pos = max(
                range(len(idxs)),
                key=lambda pos: (
                    1 if _section_meaningful_len(sections[idxs[pos]]) > 0 else 0,
                    1 if _has_own_paired_markers(sections[idxs[pos]]) else 0,
                    pos,
                ),
            )
            winner_idx = idxs[best_pos]
            losers = [i for i in idxs if i != winner_idx]
        else:
            winner_idx = idxs[0]
            losers = idxs[1:]
            base_body = list(sections[winner_idx]["body"])
            trailing_ends: list[str] = []
            while base_body and (not base_body[-1].strip() or _HTML_END_MARKER_RE.match(base_body[-1].strip())):
                ln_pop = base_body.pop()
                if _HTML_END_MARKER_RE.match(ln_pop.strip()):
                    trailing_ends.insert(0, ln_pop)

            seen_lines = {
                re.sub(r"\s+", " ", ln.strip()).lower()
                for ln in base_body
                if ln.strip() and not _HTML_START_MARKER_RE.match(ln.strip()) and not _HTML_END_MARKER_RE.match(ln.strip())
            }
            for li in losers:
                for ln in sections[li]["body"]:
                    st = ln.strip()
                    if not st or _HTML_START_MARKER_RE.match(st) or _HTML_END_MARKER_RE.match(st):
                        continue
                    lk = re.sub(r"\s+", " ", st).lower()
                    if lk not in seen_lines:
                        seen_lines.add(lk)
                        base_body.append(ln)
            base_body.extend(trailing_ends)
            merged_bodies[winner_idx] = base_body

        drop_indices.update(losers)

    out_lines: list[str] = list(preamble)
    pending_outer_starts: list[str] = []

    for idx, sec in enumerate(sections):
        if idx in drop_indices:
            u_starts, u_ends = _extract_unmatched_markers(sec)
            if u_ends:
                while out_lines and not out_lines[-1].strip():
                    out_lines.pop()
                out_lines.extend(u_ends)
            if u_starts:
                pending_outer_starts.extend(u_starts)
            continue

        while len(out_lines) >= 2 and not out_lines[-1].strip() and not out_lines[-2].strip():
            out_lines.pop()
        if out_lines and out_lines[-1].strip():
            out_lines.append("")

        if pending_outer_starts:
            out_lines.extend(pending_outer_starts)
            pending_outer_starts.clear()

        out_lines.extend(sec["lead_markers"])
        out_lines.append(sec["heading"])
        out_lines.extend(merged_bodies.get(idx, sec["body"]))

    if pending_outer_starts:
        out_lines.extend(pending_outer_starts)

    while out_lines and not out_lines[-1].strip():
        out_lines.pop()

    rebuilt_body = "\n".join(out_lines) + ("\n" if has_trailing_nl else "")
    rebuilt_full = (fm.replace("\r\n", "\n") + rebuilt_body) if fm else rebuilt_body
    if nl == "\r\n":
        rebuilt_full = rebuilt_full.replace("\n", "\r\n")
    if has_bom:
        rebuilt_full = "\ufeff" + rebuilt_full
    return rebuilt_full, dup_keys


def collect_active_vault_notes(vault_root: Path, ref_day: Optional[date] = None) -> list[Path]:
    """Единый 0-PII список активных рабочих заметок Vault для Stage 1 и pro_quality_gate."""
    today = ref_day or date.today()
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Optional[Path]) -> None:
        if not p or not p.exists():
            return
        rp = p.resolve()
        if rp not in seen and ".trash" not in str(rp).lower():
            seen.add(rp)
            found.append(p)

    daily_dir = vault_root / "Дневник"
    if daily_dir.exists():
        for off in range(14):
            d = today - timedelta(days=off)
            _add(daily_dir / f"{d.strftime('%d.%m.%Y')}.md")

    for stem in ("Финансовый учет", "Контроль и отложенные задачи", "Требуется сделать в машине"):
        _add(next((p for p in vault_root.rglob(f"{stem}.md") if ".trash" not in str(p).lower()), None))

    years_fin = {str(today.year)}
    if today.month == 1 and today.day <= 10:
        years_fin.add(str(today.year - 1))
    for p_m in sorted(vault_root.rglob("Движение финансов*.md")):
        if any(y in p_m.stem for y in years_fin):
            _add(p_m)

    goals_dir = vault_root / "Обучение" / "Цели"
    if goals_dir.exists():
        yr_tokens = {str(today.year), str(today.year + 1)}
        for p_g in sorted(goals_dir.glob("*.md")):
            low = p_g.stem.lower()
            if low.startswith(("план на ", "неделя с ")) and any(y in low for y in yr_tokens):
                _add(p_g)

    return found


def sweep_duplicate_h2_in_active_notes(
    vault_root: Path,
    ref_day: Optional[date] = None,
    apply: bool = True,
    backup_tag: str = "h2_dedup_sweep",
) -> dict[str, Any]:
    """Системный проход по всем активным заметкам: находит и (при apply=True) устраняет дубли секций ##."""
    import shutil
    from bricks.storage_paths import make_backup_dir
    from lego_core import atomic_write_text

    notes = collect_active_vault_notes(vault_root, ref_day=ref_day)
    bkp_dir: Optional[Path] = None
    found_details: list[str] = []
    cleaned_files: list[str] = []

    for md in notes:
        raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        dups = find_duplicate_h2_headings(raw)
        if not dups:
            continue
        found_details.append(f"{md.name}({', '.join(dups[:3])})")
        if apply:
            cleaned_txt, removed_keys = deduplicate_markdown_h2_sections(raw)
            if removed_keys and cleaned_txt != raw:
                if bkp_dir is None:
                    bkp_dir = make_backup_dir(backup_tag)
                shutil.copy2(md, bkp_dir / md.name)
                atomic_write_text(md, cleaned_txt)
                cleaned_files.append(f"{md.name}: -{len(removed_keys)} дубль(я) ## ({', '.join(removed_keys[:3])})")

    return {
        "scanned": len(notes),
        "found_count": len(found_details),
        "found_details": found_details,
        "cleaned_count": len(cleaned_files),
        "cleaned_files": cleaned_files,
    }
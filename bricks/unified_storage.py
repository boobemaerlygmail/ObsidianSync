from __future__ import annotations
from bricks.core_domain import get_blocked_write_stems as _get_blocked_write_stems_v79

import re
from datetime import date, datetime
from pathlib import Path

from lego_core import (
    MONTHS_RU,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    _ru_stem_sig,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    log,
    norm_dedup_key,
    parse_note_date,
    split_frontmatter,
)

# ==============================================================================
# UNIFIED_STORAGE_ENGINE_V2 (0 запросов Gemini)
# Единый модуль определения эталонного шаблона, хронологической сортировки,
# многосигнальной дедупликации и записи для ВСЕХ структурированных хранилищ Vault:
#   1) savchuka_meters    (Савчука.md)
#   2) salary_month_block (Зарплата на ПЗГО.md: "В <месяце> <год> насчитано..." + 1., 2., 3.)
#   3) flat_prepend       (Отжимание.md, обслуживание машины.md и 29 плоских трекеров)
#   4) year_month_tree    (258 древовидных хранилищ с автоопределением порядка newest/oldest)
#   5) append             (резервный формат)
# ==============================================================================

MONTHS_PREP = {
    1: "январе",
    2: "феврале",
    3: "марте",
    4: "апреле",
    5: "мае",
    6: "июне",
    7: "июле",
    8: "августе",
    9: "сентябре",
    10: "октябре",
    11: "ноябре",
    12: "декабре",
}
MONTH_NAME_TO_NUM = {v.lower(): k for k, v in MONTHS_RU.items()}
MONTH_STEM_TO_NUM = {
    "январ": 1,
    "феврал": 2,
    "март": 3,
    "апрел": 4,
    "ма": 5,
    "июн": 6,
    "июл": 7,
    "август": 8,
    "сентябр": 9,
    "октябр": 10,
    "ноябр": 11,
    "декабр": 12,
}

HUB_LINK_LINE_RE = re.compile(r"^\s*\[\[([^\]|]+)(?:\|[^\]]+)?\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
DATE_ONLY_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
YEAR_LINE_RE = re.compile(r"^(20\d{2})\s*$", flags=re.MULTILINE)  # UNIFIED_STORAGE_DATES_AND_YEAR_FIX_V23
MONTH_LINE_RE = re.compile(r"^\t([А-Яа-яЁё]+)\s*$")
TREE_DATE_IN_LINE_RE = re.compile(
    r"^\t{2,}(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))(?=\s|$|[-–:])"
)
FLAT_DATE_LINE_RE = re.compile(
    r"^\s*(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))(?:\s*[-–]\s*|\s+(?=[+\-]))(.*)$"
)

SALARY_HEADER_RE = re.compile(
    r"^В\s+([а-яё]+)\s+(20\d{2})(?:\s+года)?\s+насчита(?:но|ли)\b(.*)$",
    flags=re.IGNORECASE,
)
SALARY_ITEM_RE = re.compile(
    r"^\t+(\d+)\.\s+(?:\[\[(\d{2}\.\d{2}\.\d{4})\s*\]\]|(\d{2}\.\d{2}\.\d{4}))\s*(.*)$"
)
SALARY_ACCRUAL_FOR_RE = re.compile(
    r"\b(?:за|на)\s+(январ\w*|феврал\w*|март\w*|апрел\w*|ма[йяюе]\w*|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)(?:\s+(20\d{2}))?",
    flags=re.IGNORECASE,
)
SALARY_CALC_HEADER_RE = re.compile(
    r"в\s+(январ\w*|феврал\w*|март\w*|апрел\w*|ма[йяюе]\w*|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)(?:\s+(20\d{2}))?(?:\s+года)?\s+насчита(?:но|ли)\s*:?\s*(.+)",
    flags=re.IGNORECASE,
)

THEME_HDR_RE = re.compile(r"^\*\*(?:\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|([^*]+))\*\*\s*:?\s*$")
EMBED_IMG_RE = re.compile(r"^!\[\[[^\]]+\]\]$")
TASK_LINE_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)?\s*\[[ xX/\-]\]\s*")
SALARY_CUE_RE = re.compile(r"\b(?:зарплат\w*|аванс\w*|отпускн\w*|насчитан\w*|реестр\s*№)\b", flags=re.IGNORECASE)
AUTOSERVICE_CUE_RE = re.compile(r"\b(?:шистов\w*|автосервис\w*|спектр\w*|автоград\w*|сто\b|мастер\w*)\b", flags=re.IGNORECASE)
PUSHUP_CUE_RE = re.compile(r"\b(\d{1,3})\s*(?:раз(?:а)?\b)?\s*(?:\[\[Отжимание\|)?отжиман\w*(?:\]\])?", flags=re.IGNORECASE)
SAVCHUKA_CUE_RE = re.compile(r"\b(?:савчук\w*|счетчик\w*|показани\w*\s+счетчик|квитанц\w*|нриц|рир\b)\b", flags=re.IGNORECASE)
MILEAGE_RE = re.compile(r"\b(\d{3}\s?\d{3})\s*км\b", flags=re.IGNORECASE)
TIME_HHMM_RE = re.compile(r"\b([0-2]?\d:[0-5]\d)\b")

# UNIFIED_STORAGE_V2_2: защита реестра контроля + поддержка плоских фин. реестров + строгая чистота Слоя 2
PROTECTED_CONTROL_STEMS = {"контроль и отложенные задачи"}
MONTHLY_FIN_STEM_RE = re.compile(r"^(?:движение\s+(?:финансов|средств)|расходы)\s+в\s+", flags=re.IGNORECASE)
SALARY_PENDING_NOISE_RE = re.compile(r"(?:\bчикинов\w*\b|не\s+поступил\w*|пока\s+не\s+выплач|ожидается\s+к\s+получению|сводка\s+\d+\s+зачислен)", flags=re.IGNORECASE)
CAR_REFLECTION_NOISE_RE = re.compile(r"(?:черн\w*\s+дыр\w*|бюджет\w*|стать\w*\s+расход)", flags=re.IGNORECASE)
BODY_CHATTER_NOISE_RE = re.compile(r"(?:ягод\w*\s+годжи|пролежал\w*\s+в\s+кроват|листа\w*\s+лент|инстаграм|instagram|telegram|сильно\s+устал\w*|намерз\w*|купил|приобрел|закупил|порошок|банан|торт|сметан)", flags=re.IGNORECASE)
LEGAL_CHATTER_NOISE_RE = re.compile(r"(?:поздравил\w*\s+с\s+днем|органов\s+госбезопасн|перспектив\w*\s+служб\w*\s+его\s+дочер)", flags=re.IGNORECASE)
TRIP_CUE_RE = re.compile(r"\b(?:выезд\w*|выехал\w*|вернул\w*\s+домой|прибыти\w*\s+домой|поездк\w*)\b", flags=re.IGNORECASE)

SKIP_THEME_STEMS = {
    "финансовый учет",
    "окружение и семья",
    "взаимодействие с людьми",
    "кайдзен-час",
    "контроль и отложенные задачи",
}


def is_leading_hub_link(line: str) -> bool:
    m = HUB_LINK_LINE_RE.match(line or "")
    if not m:
        return False
    return not bool(DATE_ONLY_RE.match(m.group(1).strip()))


def _month_word_to_num(word: str) -> int | None:
    w = (word or "").strip().lower().replace("ё", "е")
    if w in ("май", "мая", "мае", "маю", "маем"):
        return 5
    for stem, num in MONTH_STEM_TO_NUM.items():
        if stem != "ма" and w.startswith(stem):
            return num
    return None


def _extract_money_sig(text: str) -> str:
    m = re.search(
        r"[+\-]?\s*(\d{1,3}(?:\s?\d{3})*(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|р\.|\s+за\s+|\s+-\s+|\s+наличн|\s+зарплат|\s+аванс)",
        text or "",
        flags=re.I,
    )
    if not m:
        return ""
    val = m.group(1).replace(" ", "").replace(",", ".")
    try:
        return f"{round(float(val)):d}"
    except ValueError:
        return ""


def detect_storage_format(target_path: Path, body: str, preferred_mode: str = "auto") -> str:
    st_low = target_path.stem.strip().lower()
    if st_low == "савчука":
        return "savchuka_meters"
    if st_low == "зарплата на пзго" or SALARY_HEADER_RE.search(body or ""):
        return "salary_month_block"
    if MONTHLY_FIN_STEM_RE.match(st_low):
        return "flat_prepend"
    has_year_tree = bool(YEAR_LINE_RE.search(body or ""))
    has_flat_prepend = any((not ln.startswith(("\t", "  "))) and FLAT_DATE_LINE_RE.match(ln.strip()) for ln in (body or "").splitlines()[:15])
    if has_flat_prepend and not has_year_tree:
        return "flat_prepend"
    if preferred_mode in ("append", "prepend"):
        return "flat_prepend" if preferred_mode == "prepend" else "append"
    return "year_month_tree"


# UNIFIED_DEDUP_V2_1: независимая от norm_dedup_key проверка даты, защита разных поездок/времени дня и нечеткое совпадение русских основ
_DEDUP_STOP_WORDS = {
    "после", "перед", "между", "через", "около", "когда", "чтобы", "который", "которая", "которое", "которые",
    "сегодня", "вчера", "завтра", "утром", "вечером", "днем", "ночью", "очень", "просто", "только", "также",
}


def _stem_sets_overlap_ratio(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    hits = 0
    for st in small:
        if st in large:
            hits += 1
            continue
        if len(st) >= 5 and any(len(ot) >= 5 and (ot.startswith(st) or st.startswith(ot)) for ot in large):
            hits += 1
    return hits / max(1, len(small))


def _extract_dedup_stems(text: str) -> set[str]:
    raw_stems = _ru_stem_sig(text or '')
    stems = {st for st in raw_stems if len(st) >= 4 and st not in _DEDUP_STOP_WORDS and not st.isdigit()}
    if not stems:
        words = re.findall(r"[а-яёa-z]{4,}", (text or "").lower())
        stems = {w[:6] for w in words if w not in _DEDUP_STOP_WORDS}
    return stems


def is_duplicate_in_storage(body: str, day_str: str, candidate: str, stem_threshold: float = 0.56) -> bool:
    date_digits = day_str.replace(".", "")
    cand_key = norm_dedup_key(candidate)
    cand_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), candidate)
    cand_stems = _extract_dedup_stems(cand_plain)
    cand_km = {m.group(1).replace(" ", "") for m in MILEAGE_RE.finditer(cand_plain)}
    cand_money = _extract_money_sig(cand_plain)
    cand_times = set(TIME_HHMM_RE.findall(cand_plain))

    for line in (body or '').splitlines():
        if not line.strip():
            continue
        if day_str not in line and date_digits not in re.sub(r"\D+", "", line):
            continue
        ek = norm_dedup_key(line)
        if cand_key and ek and (cand_key in ek or (len(ek) >= 24 and ek in cand_key)):
            return True

        line_body = re.sub(r"^\s*(?:[-*•–]|\d+\.)?\s*(?:\[\[\d{2}\.\d{2}\.\d{4}\]\]|\d{2}\.\d{2}\.\d{4})\s*[-–:]?\s*", "", line).strip()
        line_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), line_body)

        line_km = {m.group(1).replace(" ", "") for m in MILEAGE_RE.finditer(line_plain)}
        if cand_km and line_km:
            if cand_km & line_km:
                return True
            continue

        line_times = set(TIME_HHMM_RE.findall(line_plain))
        if cand_times and line_times and not (cand_times & line_times):
            continue

        line_stems = _extract_dedup_stems(line_plain)
        if cand_stems and line_stems:
            overlap = _stem_sets_overlap_ratio(cand_stems, line_stems)
            if overlap >= stem_threshold:
                return True
            if overlap >= 0.34:
                if cand_times and (cand_times & line_times):
                    return True
                if cand_money and _extract_money_sig(line_plain) == cand_money:
                    return True
    return False

def _infer_salary_accrual_period(day: date, text: str) -> tuple[int, int]:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    m_for = SALARY_ACCRUAL_FOR_RE.search(plain)
    if m_for:
        m_num = _month_word_to_num(m_for.group(1))
        if m_num is not None:
            if m_for.group(2):
                return int(m_for.group(2)), m_num
            yr = day.year - 1 if (m_num > day.month and (m_num - day.month) >= 2) else day.year
            return yr, m_num
    low = plain.lower()
    if "аванс" in low:
        return day.year, day.month
    if day.day <= 24:
        return (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)
    return day.year, day.month


def _find_salary_month_insert_pos(lines: list[str], target_yr: int, target_mo: int) -> int:
    first_hdr = None
    for idx, ln in enumerate(lines):
        hm = SALARY_HEADER_RE.match(ln.strip())
        if not hm:
            continue
        if first_hdr is None:
            first_hdr = idx
        h_mo = _month_word_to_num(hm.group(1)) or 1
        h_yr = int(hm.group(2))
        if (target_yr, target_mo) > (h_yr, h_mo):
            return idx
    if first_hdr is not None:
        return len(lines)
    ins = 0
    while ins < len(lines) and (not lines[ins].strip() or is_leading_hub_link(lines[ins])):
        ins += 1
    return ins


def insert_pzgo_salary_entry(body: str, day: date, day_str: str, entry_text: str) -> tuple[str, bool]:
    clean_entry = re.sub(
        r"^(?:\[\[\d{2}\.\d{2}\.\d{4}\]\]|\d{2}\.\d{2}\.\d{4})\s*[-–:]?\s*",
        "",
        (entry_text or "").strip(),
    ).strip()
    if not clean_entry:
        return body, False

    lines = body.splitlines()

    m_calc = SALARY_CALC_HEADER_RE.search(clean_entry)
    if m_calc and not re.search(r"(?:перевод|наличн|в кассе|поступил|выплат)", clean_entry, flags=re.I):
        m_num = _month_word_to_num(m_calc.group(1))
        if m_num:
            yr = int(m_calc.group(2)) if m_calc.group(2) else day.year
            new_hdr = f"В {MONTHS_PREP[m_num]} {yr} насчитано {m_calc.group(3).strip()}"
            for idx, ln in enumerate(lines):
                hm = SALARY_HEADER_RE.match(ln.strip())
                if hm and _month_word_to_num(hm.group(1)) == m_num and int(hm.group(2)) == yr:
                    if norm_dedup_key(ln) == norm_dedup_key(new_hdr):
                        return body, False
                    lines[idx] = new_hdr
                    return "\n".join(lines).rstrip() + "\n", True
            ins_at = _find_salary_month_insert_pos(lines, yr, m_num)
            lines[ins_at:ins_at] = [new_hdr, ""]
            return "\n".join(lines).rstrip() + "\n", True

    acc_yr, acc_mo = _infer_salary_accrual_period(day, clean_entry)
    cand_money = _extract_money_sig(clean_entry)
    cand_key = norm_dedup_key(clean_entry)
    date_digits = day_str.replace(".", "")

    for ln in lines:
        if date_digits in norm_dedup_key(ln):
            if cand_money and _extract_money_sig(ln) == cand_money:
                return body, False
            if cand_key and cand_key in norm_dedup_key(ln):
                return body, False

    blk_start = None
    for idx, ln in enumerate(lines):
        hm = SALARY_HEADER_RE.match(ln.strip())
        if hm and _month_word_to_num(hm.group(1)) == acc_mo and int(hm.group(2)) == acc_yr:
            blk_start = idx
            break

    if blk_start is not None:
        scan = blk_start + 1
        max_num = 0
        last_item_idx = blk_start
        while scan < len(lines):
            cur = lines[scan]
            if SALARY_HEADER_RE.match(cur.strip()):
                break
            if cur.strip() and not cur.startswith(("\t", "  ")):
                break
            im = SALARY_ITEM_RE.match(cur)
            if im:
                max_num = max(max_num, int(im.group(1)))
                last_item_idx = scan
            elif cur.strip():
                last_item_idx = scan
            scan += 1
        lines.insert(last_item_idx + 1, f"\t{max_num + 1}. [[{day_str}]] {clean_entry}")
        return "\n".join(lines).rstrip() + "\n", True

    ins_at = _find_salary_month_insert_pos(lines, acc_yr, acc_mo)
    lines[ins_at:ins_at] = [f"В {MONTHS_PREP[acc_mo]} {acc_yr} насчитано", f"\t1. [[{day_str}]] {clean_entry}", ""]
    return "\n".join(lines).rstrip() + "\n", True


def insert_flat_prepend_sorted(body: str, day: date, day_str: str, polished: str) -> str:
    lines = body.splitlines()
    ins_top = 0
    while ins_top < len(lines) and (not lines[ins_top].strip() or is_leading_hub_link(lines[ins_top])):
        ins_top += 1

    ins_at = ins_top
    for i in range(ins_top, len(lines)):
        m = FLAT_DATE_LINE_RE.match(lines[i].strip())
        if not m:
            if lines[i].strip():
                break
            continue
        d_val = parse_note_date(m.group(1) or m.group(2), "%d.%m.%Y")
        if d_val is not None:
            if d_val <= day:
                ins_at = i
                break
            ins_at = i + 1

    lines.insert(ins_at, f"[[{day_str}]] - {polished}")
    return "\n".join(lines).rstrip() + "\n"


def _detect_month_newest_first(lines: list[str], m_lo: int, m_hi: int, y_lo: int, y_hi: int) -> bool:
    def _dates(lo: int, hi: int) -> list[date]:
        res: list[date] = []
        for i in range(lo, hi):
            m = TREE_DATE_IN_LINE_RE.match(lines[i])
            if m:
                d_val = parse_note_date(m.group(1) or m.group(2), "%d.%m.%Y")
                if d_val is not None:
                    res.append(d_val)
        return res

    d_mo = _dates(m_lo, m_hi)
    if len(d_mo) >= 2:
        desc_v = sum(1 for a, b in zip(d_mo, d_mo[1:]) if a > b)
        asc_v = sum(1 for a, b in zip(d_mo, d_mo[1:]) if a < b)
        if desc_v != asc_v:
            return desc_v > asc_v
        if d_mo[0] != d_mo[-1]:
            return d_mo[0] > d_mo[-1]

    d_yr = _dates(y_lo, y_hi)
    if len(d_yr) >= 2:
        desc_v = sum(1 for a, b in zip(d_yr[:25], d_yr[1:26]) if a > b)
        asc_v = sum(1 for a, b in zip(d_yr[:25], d_yr[1:26]) if a < b)
        if desc_v != asc_v:
            return desc_v > asc_v
    return True


def insert_year_month_tree_smart(body: str, day: date, day_str: str, polished: str) -> str:
    year_num = day.year
    year_str = str(year_num)
    month_num = day.month
    month_str = MONTHS_RU.get(month_num, "").capitalize()
    entry_line = f"\t\t[[{day_str}]] {polished}"
    lines = body.splitlines()

    year_blocks: list[tuple[int, int, int]] = []
    idx = 0
    while idx < len(lines):
        ym = YEAR_LINE_RE.match(lines[idx])
        if ym:
            y_val = int(ym.group(1))
            y_end = idx + 1
            while y_end < len(lines):
                ln = lines[y_end]
                if ln.strip() and not ln.startswith(("\t", " ")):
                    break
                y_end += 1
            year_blocks.append((y_val, idx, y_end))
            idx = y_end
            continue
        idx += 1

    match_y = next((b for b in year_blocks if b[0] == year_num), None)
    if match_y is not None:
        _, y_idx, y_end = match_y
        month_blocks: list[tuple[int, int, int]] = []
        scan = y_idx + 1
        while scan < y_end:
            mm = MONTH_LINE_RE.match(lines[scan])
            if mm and mm.group(1).strip().lower() in MONTH_NAME_TO_NUM:
                m_val = MONTH_NAME_TO_NUM[mm.group(1).strip().lower()]
                m_end = scan + 1
                while m_end < y_end:
                    ln = lines[m_end]
                    if ln.strip() and not ln.startswith("\t\t"):
                        break
                    m_end += 1
                month_blocks.append((m_val, scan, m_end))
                scan = m_end
                continue
            scan += 1

        match_m = next((mb for mb in month_blocks if mb[0] == month_num), None)
        if match_m is not None:
            _, m_idx, m_end = match_m
            newest_first = _detect_month_newest_first(lines, m_idx + 1, m_end, y_idx + 1, y_end)
            dated: list[tuple[int, date]] = []
            for i in range(m_idx + 1, m_end):
                dm = TREE_DATE_IN_LINE_RE.match(lines[i])
                if dm:
                    d_v = parse_note_date(dm.group(1) or dm.group(2), "%d.%m.%Y")
                    if d_v is not None:
                        dated.append((i, d_v))

            if newest_first:
                ins_at = m_idx + 1
                for ln_i, d_v in dated:
                    if d_v <= day:
                        ins_at = ln_i
                        break
                    ins_at = ln_i + 1
                lines.insert(ins_at, entry_line)
            else:
                ins_at = m_end
                while ins_at > m_idx + 1 and not lines[ins_at - 1].strip():
                    ins_at -= 1
                for ln_i, d_v in dated:
                    if d_v > day:
                        ins_at = ln_i
                        break
                lines.insert(ins_at, entry_line)
        else:
            ins_m = y_end
            while ins_m > y_idx + 1 and not lines[ins_m - 1].strip():
                ins_m -= 1
            for m_val, m_start, _ in month_blocks:
                if month_num > m_val:
                    ins_m = m_start
                    break
            lines[ins_m:ins_m] = [f"\t{month_str}", entry_line]
        return "\n".join(lines).rstrip() + "\n"

    if year_blocks:
        ins_y = year_blocks[-1][2]
        for y_val, y_start, _ in year_blocks:
            if year_num > y_val:
                ins_y = y_start
                break
        lines[ins_y:ins_y] = [year_str, f"\t{month_str}", entry_line]
    else:
        ins_top = 0
        while ins_top < len(lines) and (not lines[ins_top].strip() or is_leading_hub_link(lines[ins_top])):
            ins_top += 1
        lines[ins_top:ins_top] = [year_str, f"\t{month_str}", entry_line]
    return "\n".join(lines).rstrip() + "\n"


def normalize_month_chronology_in_tree(body: str, target_year: int, target_month: int, newest_first: bool = True) -> tuple[str, int]:
    year_str = str(target_year)
    month_str = MONTHS_RU.get(target_month, "").capitalize()
    lines = body.splitlines()

    y_idx = next((i for i, l in enumerate(lines) if YEAR_LINE_RE.match(l) and l.strip() == year_str), None)
    if y_idx is None:
        return body, 0
    y_end = y_idx + 1
    while y_end < len(lines) and (not lines[y_end].strip() or lines[y_end].startswith(("\t", " "))):
        y_end += 1

    m_idx = next(
        (i for i in range(y_idx + 1, y_end) if MONTH_LINE_RE.match(lines[i]) and lines[i].strip().lower() == month_str.lower()),
        None,
    )
    if m_idx is None:
        return body, 0
    m_end = m_idx + 1
    while m_end < y_end and (not lines[m_end].strip() or lines[m_end].startswith("\t\t")):
        m_end += 1

    records: list[tuple[date | None, int, list[str]]] = []
    scan = m_idx + 1
    while scan < m_end:
        ln = lines[scan]
        if not ln.strip():
            scan += 1
            continue
        dm = TREE_DATE_IN_LINE_RE.match(ln)
        d_val = parse_note_date(dm.group(1) or dm.group(2), "%d.%m.%Y") if dm else None
        grp = [ln]
        scan += 1
        while scan < m_end and lines[scan].strip() and not TREE_DATE_IN_LINE_RE.match(lines[scan]):
            grp.append(lines[scan])
            scan += 1
        records.append((d_val, len(records), grp))

    if len(records) < 2:
        return body, 0

    def _sort_key(item: tuple[date | None, int, list[str]]):
        d_v, orig_i, _ = item
        if d_v is None:
            return (1, 0, orig_i)
        ord_val = -d_v.toordinal() if newest_first else d_v.toordinal()
        return (0, ord_val, orig_i)

    sorted_recs = sorted(records, key=_sort_key)
    moved = sum(1 for a, b in zip(records, sorted_recs) if a[1] != b[1])
    if moved == 0:
        return body, 0

    rebuilt_month: list[str] = []
    for _, _, grp in sorted_recs:
        rebuilt_month.extend(grp)
    lines[m_idx + 1 : m_end] = rebuilt_month
    return "\n".join(lines).rstrip() + "\n", moved


def write_to_storage(
    target_path: Path,
    eff_day: date,
    eff_day_str: str,
    polished: str,
    preferred_mode: str = "auto",
    backup_tag: str = "domain",
    dry_run: bool = False,
) -> bool:
    # SSOT_V32_MOVEMENT_GUARD: файлы Движение финансов управляются строго SSOT v3.2
    try:
        _st_c = str(getattr(target_path, "stem", target_path)).lower()
        # SSOT_V53_STRICT_WHITELIST
        # SSOT_V54_NO_DUP_STORAGES: жесткая блокировка дублирующих хранилищ и справочников
        # SSOT_V55_CANON_MAP_GUARD: блокировка всех упраздненных дублей и справочников
        if "движение финансов" in _st_c or _st_c.startswith("расходы в ") or _st_c in _get_blocked_write_stems_v79(): return False
    except Exception: pass
    if not target_path or not target_path.exists() or not (polished or "").strip():
        return False
    if target_path.stem.strip().lower() in PROTECTED_CONTROL_STEMS:
        return False

    raw_note = target_path.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw_note)
    fmt = detect_storage_format(target_path, body, preferred_mode=preferred_mode)

    if fmt == "savchuka_meters":
        from bricks.savchuka_and_sanitizer import (
            format_savchuka_meters_block,
            insert_savchuka_flat_note,
            insert_savchuka_meters_block,
        )
        meter_block = format_savchuka_meters_block(eff_day_str, polished)
        if meter_block:
            new_body = insert_savchuka_meters_block(body, eff_day_str, meter_block)
            if new_body is None:
                return False
        else:
            if is_duplicate_in_storage(body, eff_day_str, polished):
                return False
            new_body = insert_savchuka_flat_note(body, eff_day_str, polished)
    elif fmt == "salary_month_block":
        new_body, changed = insert_pzgo_salary_entry(body, eff_day, eff_day_str, polished)
        if not changed:
            return False
    else:
        if is_duplicate_in_storage(body, eff_day_str, polished):
            return False
        if fmt == "flat_prepend":
            new_body = insert_flat_prepend_sorted(body, eff_day, eff_day_str, polished)
        elif fmt == "append":
            trimmed = body.rstrip()
            new_body = (trimmed + f"\n[[{eff_day_str}]] {polished}\n") if trimmed else f"[[{eff_day_str}]] {polished}\n"
        else:
            new_body = insert_year_month_tree_smart(body, eff_day, eff_day_str, polished)

    if dry_run:
        return True
    backup_file(target_path, tag=backup_tag)
    from lego_core import ensure_clickable_dates_in_md
    atomic_write_text(target_path, ensure_clickable_dates_in_md((fm + new_body) if fm else new_body))
    return True


def _extract_diary_themed_facts(note_text: str) -> list[tuple[str, str]]:
    m_sec = re.search(r"(?m)^###[ \t]+Итоги и мысли\b[^\n]*\n([\s\S]*?)(?=^#{1,3}[ \t]+|\Z)", note_text or "")
    if not m_sec:
        return []
    out: list[tuple[str, str]] = []
    cur_theme = ""
    for raw_ln in m_sec.group(1).splitlines():
        st = raw_ln.strip()
        if not st or EMBED_IMG_RE.match(st) or TASK_LINE_RE.match(st):
            continue
        hm = THEME_HDR_RE.match(st)
        if hm:
            cur_theme = (hm.group(1) or hm.group(3) or "").split("/")[-1].strip()
            continue
        if not cur_theme:
            continue
        if st.endswith(":") and len(st) < 45:
            continue
        fact = re.sub(r"^[-*•–]\s+", "", st).strip()
        if len(fact) >= 8:
            out.append((cur_theme, fact))
    return out


def sync_diary_themes_to_storages(
    cfg: Config,
    vindex: FullVaultIndex,
    day: date,
    note_text: str,
    linker=None,
    proper_nouns: set[str] | None = None,
    dry_run: bool = False,
) -> list[str]:
    from bricks.domain_router import (
        EXPLICIT_CAR_CUE_RE,
        KAIZEN_ALLOWED_STEMS,
        KAIZEN_LEAK_RE,
        NON_CAR_CONTEXT_RE,
        _is_pure_fuel_refill,
        _normalize_entry_for_target,
    )
    from bricks.savchuka_and_sanitizer import (
        format_savchuka_meters_block,
        is_savchuka_payment_text,
        is_unreadable_or_code_line,
        sanitize_human_text,
    )

    facts = _extract_diary_themed_facts(note_text)
    if not facts:
        return []

    day_str = day.strftime(cfg.date_format)
    updates: list[str] = []

    def _dispatch_one(target_stem: str, raw_fact: str) -> None:
        tpath = vindex.find_note(target_stem)
        if not tpath or not tpath.exists():
            return
        t_low = tpath.stem.strip().lower()
        if t_low in SKIP_THEME_STEMS:
            return
        cleaned = clean_typography(raw_fact)
        linked = linker.link_text(cleaned) if linker is not None else cleaned
        polished = enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)
        polished = sanitize_human_text(
            re.sub(rf"^(?:\[\[{re.escape(day_str)}\]\]|{re.escape(day_str)})\s*[-–:]?\s*", "", polished).strip()
        )
        if not polished or is_unreadable_or_code_line(polished):
            return
        if t_low not in KAIZEN_ALLOWED_STEMS and KAIZEN_LEAK_RE.search(polished):
            return
        if t_low in ("машин", "автосервис", "требуется сделать в машине", "обслуживание машины"):
            if NON_CAR_CONTEXT_RE.search(polished) and not EXPLICIT_CAR_CUE_RE.search(polished):
                return

        final_text = _normalize_entry_for_target(tpath.stem, polished)
        if not final_text:
            return

        if write_to_storage(tpath, day, day_str, final_text, preferred_mode="auto", backup_tag="unified_sync", dry_run=dry_run):
            updates.append(f"{tpath.stem}: {final_text}")
            if not dry_run:
                log.info("[UNIFIED_SYNC] Дозаписано из дневника %s -> %s: %s", day_str, tpath.name, final_text[:80])

    for theme_stem, fact in facts:
        th_low = theme_stem.strip().lower()
        if th_low in SKIP_THEME_STEMS:
            continue

        if th_low in ("машин", "машина"):
            if CAR_REFLECTION_NOISE_RE.search(fact) and not MILEAGE_RE.search(fact):
                continue
            is_fuel = _is_pure_fuel_refill(fact)
            has_trip = bool(TRIP_CUE_RE.search(fact) and MILEAGE_RE.search(fact))
            if is_fuel:
                _dispatch_one("Бенз", fact)
                if has_trip:
                    _dispatch_one("машин", fact)
            elif AUTOSERVICE_CUE_RE.search(fact) and not TRIP_CUE_RE.search(fact):
                _dispatch_one("Автосервис", fact)
            else:
                if EXPLICIT_CAR_CUE_RE.search(fact) or re.search(r'\b(?:машин|авто|пробег|выезд|вернулс|прибыт|запас хода|температур|двигател|сигнализац|жидкост|масл)\w*', fact, flags=re.I):
                    _dispatch_one("машин", fact)
            continue

        if th_low in ("физическое тело", "тело и режим"):
            m_p = PUSHUP_CUE_RE.search(fact)
            if m_p:
                _dispatch_one("Отжимание", f"{m_p.group(1)} раз, простое выполнение")
            if not BODY_CHATTER_NOISE_RE.search(fact) and not m_p:
                _dispatch_one("Физическое тело", fact)
            continue

        if th_low == "пзго":
            if SALARY_CUE_RE.search(fact):
                if not SALARY_PENDING_NOISE_RE.search(fact):
                    _dispatch_one("Зарплата на ПЗГО", fact)
            elif not re.search(r'\b(?:рассол|капуст)\w*', fact, flags=re.I):
                _dispatch_one("ПЗГО", fact)
            continue

        if th_low == "мой дом":
            if SAVCHUKA_CUE_RE.search(fact):
                if format_savchuka_meters_block(day_str, fact):
                    _dispatch_one("Савчука", fact)
                elif is_savchuka_payment_text(fact):
                    _dispatch_one("Коммунальные платежи", fact)
                else:
                    _dispatch_one("Савчука", fact)
            elif re.search(r'\bшуруповерт\w*', fact, flags=re.I):
                _dispatch_one("Инструменты и усовершенствования", fact)
            elif MILEAGE_RE.search(fact) and re.search(r'\bпродукт\w*', fact, flags=re.I):
                continue
            else:
                _dispatch_one("Мой дом", fact)
            continue

        if th_low in ("мои правовые и судебные дела", "право"):
            if LEGAL_CHATTER_NOISE_RE.search(fact):
                continue
            _dispatch_one("Мои правовые и судебные дела", fact)
            continue

        _dispatch_one(theme_stem, fact)
    return updates

# V57_SINGLE_DATE_LINE_HOOK: жесткий инвариант «1 дата = 1 строка» для всех хранилищ
_BASE_ATOMIC_WRITE_US = atomic_write_text


def atomic_write_text(path, content, *args, **kwargs):
    try:
        from pathlib import Path as _p57
        from bricks.date_line_merger import consolidate_same_date_lines as _merge57
        _tp = _p57(path)
        if _tp.suffix.lower() == ".md" and isinstance(content, str):
            content, _ = _merge57(content, stem=_tp.stem)
    except Exception:
        pass
    return _BASE_ATOMIC_WRITE_US(path, content, *args, **kwargs)

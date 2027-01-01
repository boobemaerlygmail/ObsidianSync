from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from bricks.audio_ai import FatalGeminiError, call_gemini_structured, create_gemini_client
from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import PromptBundle
from lego_core import (
    BASE_DIR,
    FENCE,
    MONTHS_RU,
    PASSWORD_FILE_RE,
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
    lowercase_leading_word,
    norm_dedup_key,
    norm_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
FSSP_STATE_PATH = HANDOFF_DIR / "fssp_audit_state.json"
FSSP_LEDGER_PATH = HANDOFF_DIR / "fssp_ledger.json"
FSSP_REPORT_PATH = HANDOFF_DIR / "fssp_audit_report.md"

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
SKIP_DAILY_SECS = (
    "приоритетные задачи", "задачи и планы", "корректировка плана", "план на",
    "невыполненн", "уведомления обработки", "контроль", "отложенные задачи",
    "сводка изменений", "исчерпывающий ответ",
)
# FSSP_KAIZEN_GUARD_V2: исключаем Вектор к целям/Инсайты и все Кайдзен/SDCA-строки на входе и выходе ФССП
FSSP_SKIP_EXTRA_SECS = ("вектор к целям", "ключевые инсайты", "сводка изменений", "уведомления", "журнал результатов", "кайдзен", "исчерпывающий ответ")
FSSP_KAIZEN_RE = re.compile(r"(?:сдвиг\s*\+1%|гэмба|потери\s*(?:\([^)]*(?:муда|мура|мури)[^)]*\)|(?:муда|мура|мури)(?:\s*/\s*(?:муда|мура|мури))*)|пока-ёк[эе]|5\s*почему|первопричина\s*\(5|вектор к целям|(?:^|\b)(?:\[\[)?стандарт(?:\|[^\]]+)?(?:\]\])?\s*\(sdca\)|\(sdca\))", flags=re.IGNORECASE)

PLAN_TASK_LINE_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)?\s*\[[ xX/\-]\]\s*")
PLAN_META_RE = re.compile(r"\*\((?:из\s+|перенесено в план)", flags=re.IGNORECASE)

EXPLICIT_IP_RE = re.compile(r"(?:№\s*)?(\d{3,8}[/-]\d{2}[/-]\d{4,6}[-–](?:ИП|СД))\b", flags=re.IGNORECASE)
OPENED_DATE_RE = re.compile(r"(?:ИП\s+[\d/-]+-ИП|возбужд\w*)\s+от\s+(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?", flags=re.IGNORECASE)
AMOUNT_RE = re.compile(r"(?:на\s+сумму|сумм[аеу]\w*|взыскани\w*\s+на|долг\w*)\s*[: ]?\s*(\d[\d\s]{1,12}(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|р\.)", flags=re.IGNORECASE)
DATE_ANY_RE = re.compile(r"(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|\b(\d{2}\.\d{2}\.\d{4})\b)")

KNOWN_BANKS = (
    ("Сбербанк", re.compile(r"\bсбер\w*\b", flags=re.IGNORECASE)),
    ("ВТБ", re.compile(r"\bвтб\b", flags=re.IGNORECASE)),
    ("ОЗОН Банк", re.compile(r"\bозон\s*банк\w*\b", flags=re.IGNORECASE)),
    ("Т-Банк", re.compile(r"\b(?:т-банк\w*|тинькофф\w*)\b", flags=re.IGNORECASE)),
    ("Альфа-Банк", re.compile(r"\bальфа[- ]?банк\w*\b", flags=re.IGNORECASE)),
    ("Совкомбанк", re.compile(r"\bсовкомбанк\w*\b", flags=re.IGNORECASE)),
    ("Газпромбанк", re.compile(r"\bгазпромбанк\w*\b", flags=re.IGNORECASE)),
    ("УБРиР", re.compile(r"\bубрир\b", flags=re.IGNORECASE)),
    ("Почта Банк", re.compile(r"\bпочта\s*банк\w*\b", flags=re.IGNORECASE)),
    ("Райффайзенбанк", re.compile(r"\bрайффайзен\w*\b", flags=re.IGNORECASE)),
)

FSSP_CUE_RE = re.compile(
    r"(?:\bип\s*№?\s*\d|\b\d{3,8}[/-]\d{2}[/-]\d{4,6}[-–](?:ип|сд)\b|"
    r"\b(?:исполнительн\w*\s+производств\w*|фссп|гуфссп|пристав\w*|взыскател\w*|взыскани\w*|"
    r"судебн\w*\s+приказ\w*|исполнительн\w*\s+лист\w*|арест\w*\s+(?:счет|карт|имущ|денег|средств)|"
    r"ограничени\w*\s+(?:выезд|регистрац|прав|счет)|запрет\w*\s+регистрац\w*|постановлени\w*\s+(?:пристав|фссп|о\s+возбужд|об\s+оконч|о\s+прекращ|об\s+обращ|о\s+снят|о\s+сохран|об\s+отмен)|"
    r"прожиточн\w*\s+минимум\w*|сохранени\w*\s+пм|снят\w*\s+(?:арест|ограничен|запрет)|"
    r"удержани\w*\s+из\s+зарплат|обращени\w*\s+взыскан)\b)",
    flags=re.IGNORECASE,
)
FSSP_NOTE_NAME_RE = re.compile(
    r"(?:ип\b|фссп|гуфссп|пристав|исполнительн|прожиточн|правовые и судебные|суд|взыскан|банкротств|бербич|балбашов|харьков|самоцвет)",
    flags=re.IGNORECASE,
)
SKIP_REG_STEMS = {
    "контроль и отложенные задачи",
    "системные инструкции lego",
    "финансовый учет",
}
THIRD_PARTY_CUE_RE = re.compile(r"\b(?:бербич\w*|балбашов\w*|харьков\w*|пзго|ооо\s+пзго)\b", flags=re.IGNORECASE)

MAX_BATCH_CHARS = 14000
MAX_BATCH_DATES = 15


class FsspEventItem(BaseModel):
    ip_number: str = Field(default="", description="Точный номер ИП (например 60734/26/66060-ИП), если указан; иначе пусто")
    case_label: str = Field(description="Короткое устойчивое название дела/ИП")
    event_date: str = Field(description="Точная дата события/изменения строго дд.мм.гггг (<= сегодня)")
    opened_date: str = Field(default="", description="Дата возбуждения ИП строго дд.мм.гггг, если указана; иначе пусто")
    creditor: str = Field(default="", description="Кто взыскатель (организация, банк, ФНС или ФИО)")
    debtor_role: Literal["personal", "creditor_me", "third_party"] = Field(
        description="personal - личное ИП владельца; creditor_me - владелец взыскатель; third_party - ИП контрагентов/третьих лиц"
    )
    amount_rub: float = Field(default=0.0, description="Сумма взыскания в рублях; если не указана - 0.0")
    status: Literal["активно", "приостановлено", "прекращено", "окончено", "неизвестно"] = Field(default="неизвестно")
    bailiff_office: str = Field(default="", description="Отдел ФССП / пристав")
    measures_imposed: list[str] = Field(default_factory=list, description="Наложенные ограничительные/принудительные меры")
    measures_lifted: list[str] = Field(default_factory=list, description="Снятые меры / отмена обращения взыскания / сохранение ПМ")
    banks: list[str] = Field(default_factory=list, description="Затронутые банки")
    action_text: str = Field(description="Подробный факт события без даты в начале, без длинного тире и без двойных двоеточий")


class FsspBatchExtraction(BaseModel):
    events: list[FsspEventItem] = Field(default_factory=list)


def _fmt_rub(val: float) -> str:
    if val <= 0:
        return "не указана"
    if abs(val - round(val)) >= 0.005:
        s = f"{val:,.2f}".replace(",", " ").replace(".", ",")
        return f"{s} руб."
    return f"{round(val):,}".replace(",", " ") + " руб."


def normalize_ip_display(raw: str) -> str:
    s = (raw or "").strip().upper().replace("–", "-").replace("—", "-")
    s = re.sub(r"^(?:ИП\s*№?\s*|№\s*)", "", s)
    s = re.sub(r"\s+", "", s)
    return s


def ip_to_safe_stem(ip_num: str, case_label: str = "") -> str:
    """Windows-безопасное имя карточки ИП по стандарту владельца: '№ 60734-26-66060-ИП'."""
    norm = normalize_ip_display(ip_num)
    if norm:
        safe = re.sub(r"[/\\]", "-", norm)
        safe = re.sub(r'[<>:"|?*]', "", safe).strip(" .")
        return f"№ {safe}"
    lbl = clean_typography(case_label or "ИП без номера")
    lbl = re.sub(r'[<>:"/\\|?*]', "-", lbl).strip(" .")
    return f"ИП — {lbl[:60]}"


def _canonical_ip_key(ip_num: str) -> str:
    """Объединяет '60734/26/66060-ИП' и '60734-26-66060-ИП' в один ключ."""
    norm = normalize_ip_display(ip_num)
    return re.sub(r"[/\\]", "-", norm) if norm else ""


def _make_case_key(ev: dict) -> str:
    ck_ip = _canonical_ip_key(str(ev.get("ip_number") or ""))
    if ck_ip and len(ck_ip) >= 5:
        return f"ip:{ck_ip}"
    role = str(ev.get("debtor_role") or "personal")
    cred = norm_key(str(ev.get("creditor") or ""))
    lbl = norm_key(str(ev.get("case_label") or ""))
    base = cred if len(cred) >= 3 else lbl
    stems = sorted({st for st in _ru_stem_sig(base) if len(st) >= 4})[:3]
    sig = "_".join(stems) if stems else re.sub(r"[^a-zа-я0-9]+", "", base)[:24]
    return f"{role}:{sig or 'general'}"


def _load_fssp_cache(reset_cache: bool, cutoff: date, date_fmt: str) -> dict:
    empty = {"schema_version": 2, "batches": {}}
    if reset_cache or not FSSP_STATE_PATH.exists():
        return empty
    try:
        raw = FSSP_STATE_PATH.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return empty
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("batches"), dict):
            return empty
        clean_b: dict = {}
        for bh, evs in data["batches"].items():
            if not isinstance(evs, list):
                continue
            if any((d := parse_note_date(str((e or {}).get("event_date") or ""), date_fmt)) is not None and d > cutoff for e in evs):
                continue
            clean_b[bh] = evs
        return {"schema_version": 2, "batches": clean_b}
    except (OSError, json.JSONDecodeError, ValueError):
        backup_file(FSSP_STATE_PATH, tag="fssp_cache_corrupt")
    return empty


def _save_fssp_cache(cache: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(FSSP_STATE_PATH, json.dumps(cache, ensure_ascii=False, indent=2) + "\n")


def collect_fssp_excerpts(
    vindex: FullVaultIndex,
    cutoff: date,
    since: date | None = None,
) -> tuple[dict[date, list[str]], list[tuple[str, str]], int]:
    daily_excerpts: dict[date, list[str]] = {}
    skipped_future = 0

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > cutoff:
            skipped_future += 1
            continue
        if since is not None and day < since:
            continue
        if not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = redact_passwords_only(body)
        lines = body.splitlines()
        in_fence = False
        skip_sec = False
        hits: list[str] = []
        seen: set[str] = set()

        idx = 0
        while idx < len(lines):
            ln = lines[idx]
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                idx += 1
                continue
            if in_fence:
                idx += 1
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                h_low = hm.group(2).lower()
                skip_sec = any(k in h_low for k in SKIP_DAILY_SECS) or any(k in h_low for k in FSSP_SKIP_EXTRA_SECS)
                idx += 1
                continue
            if skip_sec or not ln.strip():
                idx += 1
                continue
            if PLAN_TASK_LINE_RE.match(ln) or PLAN_META_RE.search(ln):
                # Пропускаем плановую задачу и все её вложенные подзадачи
                base_t = len(ln) - len(ln.lstrip())
                idx += 1
                while idx < len(lines) and lines[idx].strip() and (len(lines[idx]) - len(lines[idx].lstrip())) > base_t:
                    idx += 1
                continue

            block = [ln.strip()]
            scan = idx + 1
            if re.match(r"^\s*(?:[-*]|\d+\.)\s+", ln):
                base_ind = len(ln) - len(ln.lstrip())
                while scan < len(lines):
                    nxt = lines[scan]
                    if not nxt.strip() or nxt.lstrip().startswith(FENCE) or HEADING_RE.match(nxt):
                        break
                    if (len(nxt) - len(nxt.lstrip())) > base_ind:
                        block.append(nxt.strip())
                        scan += 1
                        continue
                    break
            unit = " ".join(block).strip()
            if unit and FSSP_CUE_RE.search(unit) and not FSSP_KAIZEN_RE.search(unit):
                dk = norm_dedup_key(unit)
                if dk and dk not in seen:
                    seen.add(dk)
                    hits.append(unit[:2500])
            idx = scan

        if hits:
            daily_excerpts[day] = hits

    # Недневниковые заметки (включая существующий хаб «исполнительные производства.md» и отдельные карточки «№ ...-ИП.md»)
    undated_refs: list[tuple[str, str]] = []
    for _, md in vindex.regular_notes:
        if PASSWORD_FILE_RE.search(md.stem) or norm_key(md.stem) in SKIP_REG_STEMS or norm_key(md.stem) in vindex.blacklist:
            continue
        # Планы недели/месяца/года не являются источником фактов для карточек ИП
        if any(pt.lower() == "цели" for pt in md.parts) or md.stem.lower().startswith(("план на ", "неделя с ", "анализ ")):
            continue
        is_ip_card = bool(EXPLICIT_IP_RE.search(md.stem))
        if not (is_ip_card or FSSP_NOTE_NAME_RE.search(md.stem)):
            continue
        try:
            raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        body = redact_passwords_only(split_frontmatter(raw)[1])
        in_fence = False
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence or not ln.strip():
                continue
            s = ln.strip()
            if s.startswith("|") or s.startswith("#") or s.startswith("🧭") or PLAN_TASK_LINE_RE.match(ln) or PLAN_META_RE.search(s):
                continue
            if not (is_ip_card or FSSP_CUE_RE.search(s)):
                continue
            m_d = DATE_ANY_RE.search(s)
            if m_d:
                d_str = m_d.group(1) or m_d.group(2)
                dt = parse_note_date(d_str, "%d.%m.%Y")
                if dt is not None and dt <= cutoff and (since is None or dt >= since):
                    prefix = f"[{md.stem}] "
                    entry = prefix + s[:2500]
                    bkt = daily_excerpts.setdefault(dt, [])
                    dk = norm_dedup_key(s)
                    if dk and not any(norm_dedup_key(x) == dk for x in bkt):
                        bkt.append(entry)
                    continue
            if len(undated_refs) < 40:
                undated_refs.append((md.stem, s[:300]))

    return daily_excerpts, undated_refs, skipped_future


def extract_fssp_events_offline(
    daily_excerpts: dict[date, list[str]],
    cutoff: date,
    date_fmt: str = "%d.%m.%Y",
) -> list[dict]:
    """Детерминированный офлайн-парсер (0 вызовов API): извлекает все явные ИП (№ ...-ИП), даты, суммы, банки и меры."""
    events: list[dict] = []
    for dt, units in sorted(daily_excerpts.items()):
        if dt > cutoff:
            continue
        d_str = dt.strftime(date_fmt)
        for raw_u in units:
            # Убираем префикс источника [имя заметки] для чистого текста, но сохраняем номер ИП из имени заметки
            src_stem = ""
            u = raw_u
            m_src = re.match(r"^\[([^\]]+)\]\s*(.+)$", raw_u)
            if m_src:
                src_stem, u = m_src.group(1), m_src.group(2)

            ip_matches = EXPLICIT_IP_RE.findall(u)
            if not ip_matches and src_stem:
                ip_matches = EXPLICIT_IP_RE.findall(src_stem)
            if not ip_matches:
                continue

            # Убираем ведущую дату из текста события
            if PLAN_TASK_LINE_RE.match(u) or PLAN_META_RE.search(u) or " - [ ] " in u or " - [x] " in u:
                continue
            clean_act = re.sub(r"^(?:[-*•–]\s*)?(?:\[\[\d{2}\.\d{2}\.\d{4}\]\]|\d{2}\.\d{2}\.\d{4})\s*[-–:]?\s*", "", u).strip()
            if PLAN_TASK_LINE_RE.match(clean_act) or FSSP_KAIZEN_RE.search(clean_act):
                continue
            if len(clean_act) < 6:
                continue

            # Извлечение реквизитов регулярными выражениями
            m_op = OPENED_DATE_RE.search(u)
            opened_s = m_op.group(1) if m_op else ""

            amt = 0.0
            m_amt = AMOUNT_RE.search(u)
            if m_amt:
                try:
                    amt = float(m_amt.group(1).replace(" ", "").replace(",", "."))
                except ValueError:
                    amt = 0.0

            banks = [b_name for b_name, b_rx in KNOWN_BANKS if b_rx.search(u)]

            creditor = ""
            m_cred = re.search(r"\bот\s+(ВТБ|Сбербанк\w*|ФНС|ИФНС|Т-Банк\w*|Альфа-Банк\w*|Совкомбанк\w*|УБРиР|ПАО\s+[А-ЯЁа-яё\"«»\s]{2,30}|ООО\s+[А-ЯЁа-яё\"«»\s]{2,30})", u, flags=re.IGNORECASE)
            if m_cred:
                creditor = m_cred.group(1).strip()

            u_low = u.lower()
            status = "неизвестно"
            if any(k in u_low for k in ("прекращении ип", "прекращении исполнительного", "ип прекращ", "производство прекращ", "прекратить ип", "прекращено ип")):
                status = "прекращено"
            elif any(k in u_low for k in ("окончани", "окончен", "окончить", "окончено", "ст. 46", "ст.46")):
                status = "окончено"
            elif "приостанов" in u_low:
                status = "приостановлено"
            elif any(k in u_low for k in ("возбужд", "действующ", "арест", "обращени", "списан", "взыскан")) and not any(k in u_low for k in ("отмене мер", "снят", "снятии")):
                status = "активно"

            imposed: list[str] = []
            lifted: list[str] = []
            if any(k in u_low for k in ("отмене мер", "снят", "снятии", "сохранени")):
                if "отмене мер по обращению взыскания" in u_low:
                    lifted.append("отмена мер по обращению взыскания")
                elif "сохранени" in u_low and ("прожиточн" in u_low or "пм" in u_low):
                    lifted.append("сохранение прожиточного минимума")
                else:
                    lifted.append("снятие/отмена ограничительных мер")
            elif any(k in u_low for k in ("арест", "обращени", "удержан", "запрет", "списан")):
                if "арест" in u_low:
                    imposed.append("арест счетов/средств")
                if "запрет" in u_low:
                    imposed.append("запрет регистрационных действий")
                if "списан" in u_low or "обращени" in u_low:
                    imposed.append("обращение взыскания / списание средств")

            role = "third_party" if THIRD_PARTY_CUE_RE.search(u) else "personal"

            for raw_ip in dict.fromkeys(ip_matches):
                ip_disp = normalize_ip_display(raw_ip)
                events.append(
                    {
                        "ip_number": ip_disp,
                        "case_label": ip_to_safe_stem(ip_disp),
                        "event_date": d_str,
                        "opened_date": opened_s,
                        "creditor": creditor,
                        "debtor_role": role,
                        "amount_rub": amt,
                        "status": status,
                        "bailiff_office": "",
                        "measures_imposed": imposed,
                        "measures_lifted": lifted,
                        "banks": banks,
                        "action_text": clean_act,
                    }
                )
    return events


def consolidate_fssp_cases(
    raw_events: list[dict],
    cutoff: date,
    date_fmt: str = "%d.%m.%Y",
) -> list[dict]:
    cases: dict[str, dict] = {}

    for ev in raw_events:
        d_raw = str(ev.get("event_date") or "").strip()
        dt = parse_note_date(d_raw, date_fmt)
        if dt is None or dt > cutoff:
            continue
        act_txt = str(ev.get("action_text") or "").strip()
        if not act_txt:
            continue

        ck = _make_case_key(ev)
        c = cases.get(ck)
        if c is None:
            ip_norm = normalize_ip_display(str(ev.get("ip_number") or ""))
            c = {
                "case_key": ck,
                "ip_number": ip_norm,
                "note_stem": ip_to_safe_stem(ip_norm, str(ev.get("case_label") or "")),
                "case_label": str(ev.get("case_label") or "").strip(),
                "debtor_role": str(ev.get("debtor_role") or "personal"),
                "creditor": str(ev.get("creditor") or "").strip(),
                "opened_date": "",
                "opened_iso": "",
                "last_changed_date": dt.strftime(date_fmt),
                "last_changed_iso": dt.isoformat(),
                "amount_rub": 0.0,
                "amount_history": [],
                "status": "неизвестно",
                "status_iso": "",
                "bailiff_office": "",
                "measures_imposed": [],
                "measures_lifted": [],
                "banks": [],
                "events": [],
            }
            cases[ck] = c

        ipn = normalize_ip_display(str(ev.get("ip_number") or ""))
        if ipn:
            # Предпочитаем канонический формат со слэшами для отображения номера (60734/26/66060-ИП), а note_stem всегда с дефисами
            if not c["ip_number"] or ("/" in ipn and "/" not in c["ip_number"]):
                c["ip_number"] = ipn
            c["note_stem"] = ip_to_safe_stem(c["ip_number"], c["case_label"])

        cred = str(ev.get("creditor") or "").strip()
        if cred and (not c["creditor"] or len(cred) > len(c["creditor"])):
            c["creditor"] = cred
        boff = str(ev.get("bailiff_office") or "").strip()
        if boff and len(boff) > len(c["bailiff_office"]):
            c["bailiff_office"] = boff

        op_raw = str(ev.get("opened_date") or "").strip()
        op_dt = parse_note_date(op_raw, date_fmt) if op_raw else None
        if op_dt is not None and op_dt <= cutoff:
            if not c["opened_iso"] or op_dt.isoformat() < c["opened_iso"]:
                c["opened_iso"] = op_dt.isoformat()
                c["opened_date"] = op_dt.strftime(date_fmt)

        if dt.isoformat() > c["last_changed_iso"]:
            c["last_changed_iso"] = dt.isoformat()
            c["last_changed_date"] = dt.strftime(date_fmt)

        try:
            amt = round(float(ev.get("amount_rub") or 0.0), 2)
        except (TypeError, ValueError):
            amt = 0.0
        if amt > 0:
            c["amount_history"].append((dt.isoformat(), dt.strftime(date_fmt), amt))

        st_val = str(ev.get("status") or "неизвестно").strip()
        if st_val != "неизвестно":
            d_iso = dt.isoformat()
            is_term_new = st_val in ("окончено", "прекращено")
            is_term_cur = c["status"] in ("окончено", "прекращено")
            if d_iso > c["status_iso"] or (d_iso == c["status_iso"] and (is_term_new or not is_term_cur)):
                c["status"] = st_val
                c["status_iso"] = d_iso

        for m_imp in ev.get("measures_imposed") or []:
            ms = clean_typography(str(m_imp or "").strip())
            if ms and not any(norm_dedup_key(ms) == norm_dedup_key(x) for x in c["measures_imposed"]):
                c["measures_imposed"].append(ms)
        for m_lft in ev.get("measures_lifted") or []:
            ms = clean_typography(str(m_lft or "").strip())
            if ms and not any(norm_dedup_key(ms) == norm_dedup_key(x) for x in c["measures_lifted"]):
                c["measures_lifted"].append(ms)
        for bnk in ev.get("banks") or []:
            bs = clean_typography(str(bnk or "").strip())
            if bs and not any(norm_key(bs) == norm_key(x) for x in c["banks"]):
                c["banks"].append(bs)

        is_dup = False
        cand_dk = norm_dedup_key(act_txt)
        cand_stems = {st for st in _ru_stem_sig(act_txt) if len(st) >= 4}
        for idx_e, prev_e in enumerate(c["events"]):
            if prev_e["date_iso"] == dt.isoformat():
                pdk = norm_dedup_key(prev_e["text"])
                same = cand_dk == pdk or (len(cand_dk) >= 14 and (cand_dk in pdk or pdk in cand_dk))
                if not same and cand_stems:
                    p_stems = {st for st in _ru_stem_sig(prev_e["text"]) if len(st) >= 4}
                    if p_stems and (len(cand_stems & p_stems) / min(len(cand_stems), len(p_stems))) >= 0.65:
                        same = True
                if same:
                    if len(act_txt) > len(prev_e["text"]):
                        c["events"][idx_e]["text"] = act_txt
                    is_dup = True
                    break
        if not is_dup:
            c["events"].append(
                {
                    "date_iso": dt.isoformat(),
                    "date_str": dt.strftime(date_fmt),
                    "year": dt.year,
                    "month": dt.month,
                    "text": act_txt,
                }
            )

    result: list[dict] = []
    for c in cases.values():
        if not c["events"]:
            continue
        c["events"].sort(key=lambda x: x["date_iso"], reverse=True)
        if not c["opened_date"]:
            earliest = c["events"][-1]
            c["opened_date"] = earliest["date_str"]
            c["opened_iso"] = earliest["date_iso"]
        if c["status"] == "неизвестно":
            c["status"] = "активно"
        if c["amount_history"]:
            c["amount_history"].sort(key=lambda x: x[0])
            c["amount_rub"] = c["amount_history"][-1][2]
        result.append(c)

    result.sort(key=lambda x: (x["last_changed_iso"], x["amount_rub"]), reverse=True)
    return result


def _polish_fssp_text(
    text: str,
    vindex: FullVaultIndex,
    linker: EntityLinker | None,
    proper_nouns: set[str] | None,
) -> str:
    cleaned = clean_typography(text).strip()
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)


def render_single_ip_card_markdown(
    c: dict,
    hub_stem: str,
    vindex: FullVaultIndex,
    linker: EntityLinker | None,
    proper_nouns: set[str] | None,
    ref_date: date,
) -> str:
    """Рендерит отдельную карточку ИП (детальная статистика + хронологическое дерево)."""
    ref_str = ref_date.strftime("%d.%m.%Y")

    def pol(s: str) -> str:
        return _polish_fssp_text(s, vindex, linker, proper_nouns)

    lines: list[str] = [
        "---",
        "tags:",
        "  - fssp-case",
        "  - legal",
        "  - lego-system",
        f"updated: {ref_str}",
        "---",
        "",
        f"[[{hub_stem}]]",
        "",
        f"# {c['note_stem']}",
        "",
        "## 📋 Детальная статистика и досье ИП",
        f"– номер ИП: {c['ip_number'] or 'не установлен'}",
        f"– когда образовалось: [[{c['opened_date']}]] | последнее изменение: [[{c['last_changed_date']}]]",
        f"– взыскатель: {pol(c['creditor']) if c['creditor'] else 'не установлен'}",
        f"– актуальная сумма взыскания: {_fmt_rub(c['amount_rub'])}",
        f"– статус: {c['status']}",
        f"– всего зафиксировано событий: {len(c['events'])}",
    ]
    if c["bailiff_office"]:
        lines.append(f"– отдел / пристав ФССП: {pol(c['bailiff_office'])}")
    if c["banks"]:
        lines.append(f"– затронутые банки: {pol(', '.join(c['banks']))}")
    else:
        lines.append("– затронутые банки: не указаны")
    if c["measures_imposed"]:
        lines.append("– наложенные ограничительные и принудительные меры:")
        for mi in c["measures_imposed"]:
            lines.append(f"  – {lowercase_leading_word(pol(mi), proper_nouns)}")
    if c["measures_lifted"]:
        lines.append("– снятые меры и защитные решения:")
        for ml in c["measures_lifted"]:
            lines.append(f"  – {lowercase_leading_word(pol(ml), proper_nouns)}")

    lines.extend(["", "## 📅 Хронология действий и изменений", ""])
    grouped: dict[int, dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for ev in c["events"]:
        grouped[int(ev["year"])][int(ev["month"])].append(ev)

    for y in sorted(grouped.keys(), reverse=True):
        lines.append(str(y))
        for m_num in sorted(grouped[y].keys(), reverse=True):
            lines.append(f"\t{MONTHS_RU.get(m_num, '').capitalize()}")
            for ev in sorted(grouped[y][m_num], key=lambda x: x["date_iso"], reverse=True):
                ev_txt = pol(ev["text"])
                ev_txt = re.sub(rf"^(?:\[\[{re.escape(ev['date_str'])}\]\]|{re.escape(ev['date_str'])})\s*[-–:]?\s*", "", ev_txt).strip()
                lines.append(f"\t\t[[{ev['date_str']}]] {ev_txt}")

    return "\n".join(lines).rstrip() + "\n"


def render_fssp_hub_markdown(
    cases: list[dict],
    vindex: FullVaultIndex,
    linker: EntityLinker | None,
    proper_nouns: set[str] | None,
    ref_date: date,
) -> str:
    """Рендерит хаб 'исполнительные производства.md': только кликабельные ссылки на карточки ИП и сводная таблица."""
    ref_str = ref_date.strftime("%d.%m.%Y")

    def pol(s: str) -> str:
        return _polish_fssp_text(s, vindex, linker, proper_nouns)

    def cell(s: str) -> str:
        return pol(s).replace("|", "/").replace("\n", " ").strip() or "—"

    legal_hub = vindex.find_note("Мои правовые и судебные дела")
    top_nav = f"🧭 [[Цели на 55 лет]] -> [[{legal_hub.stem}]]" if (legal_hub and legal_hub.exists()) else "🧭 [[Цели на 55 лет]]"
    top_nav = vindex.reconcile_wikilinks(top_nav)

    personal_active = [c for c in cases if c["debtor_role"] == "personal" and c["status"] not in ("прекращено", "окончено")]
    personal_closed = [c for c in cases if c["debtor_role"] == "personal" and c["status"] in ("прекращено", "окончено")]
    other_cases = [c for c in cases if c["debtor_role"] != "personal"]

    lines: list[str] = [
        "---",
        "tags:",
        "  - fssp",
        "  - enforcement",
        "  - legal",
        "  - lego-system",
        f"updated: {ref_str}",
        "---",
        "",
        top_nav,
        "",
        f"# Исполнительные производства (реестр на [[{ref_str}]])",
        f"– всего производств: {len(cases)} | личных активных: {len(personal_active)} | оконченных/прекращённых: {len(personal_closed)} | контрагентов: {len(other_cases)}",
        "",
    ]

    for sec_title, bucket in (
        ("## 🟥 Действующие и на контроле", personal_active),
        ("## 🟩 Оконченные и прекращённые", personal_closed),
        ("## ⚖️ ИП контрагентов и третьих лиц", other_cases),
    ):
        if not bucket:
            continue
        lines.append(sec_title)
        for c in bucket:
            cred = f" — {pol(c['creditor'])}" if c["creditor"] else ""
            banks_s = f" | банки: {pol(', '.join(c['banks']))}" if c["banks"] else ""
            lines.append(
                f"– [[{c['note_stem']}]]{cred} | {_fmt_rub(c['amount_rub'])} | {c['status']} | изм. [[{c['last_changed_date']}]]{banks_s}"
            )
        lines.append("")

    lines.extend(
        [
            "## 📊 Сводная таблица (нажмите на номер ИП для детальной статистики и хронологии)",
            "| Исполнительное производство | Возбуждено | Взыскатель | Сумма | Статус | Банки и меры | Изменено |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for c in cases:
        banks_s = ", ".join(c["banks"]) if c["banks"] else "—"
        meas_s = "; ".join((c["measures_lifted"][:2] or c["measures_imposed"][:2]))
        bm_col = f"{banks_s} ({meas_s})" if meas_s else banks_s
        lines.append(
            f"| [[{c['note_stem']}]] | [[{c['opened_date']}]] | {cell(c['creditor'] or 'не указан')} | "
            f"{_fmt_rub(c['amount_rub'])} | {c['status']} | {cell(bm_col)} | [[{c['last_changed_date']}]] |"
        )

    return "\n".join(lines).rstrip() + "\n"


def _resolve_fssp_hub_path(cfg: Config, vindex: FullVaultIndex) -> Path:
    # Сохраняем существующий файл и его точный регистр/путь (29 обратных ссылок!)
    found = vindex.find_note("исполнительные производства") or vindex.find_note("Исполнительные производства")
    if found and found.exists():
        return found
    legal_hub = vindex.find_note("Мои правовые и судебные дела")
    if legal_hub and legal_hub.exists():
        return legal_hub.parent / "исполнительные производства.md"
    return cfg.vault_root / "исполнительные производства.md"


def _resolve_ip_card_path(cfg: Config, vindex: FullVaultIndex, hub_path: Path, note_stem: str) -> Path:
    existing = vindex.find_note(note_stem)
    if existing and existing.exists():
        return existing
    # Если в Vault уже есть папка для карточек ИП или отдельные файлы № *-ИП.md, кладём рядом
    for _, md in vindex.regular_notes:
        if EXPLICIT_IP_RE.search(md.stem):
            return md.parent / f"{note_stem}.md"
    cards_dir = hub_path.parent / "Исполнительные производства"
    cards_dir.mkdir(parents=True, exist_ok=True)
    return cards_dir / f"{note_stem}.md"


def run_fssp_audit(
    cfg: Config,
    vindex: FullVaultIndex,
    prompts: PromptBundle | None = None,
    apply: bool = False,
    since: date | None = None,
    reset_cache: bool = False,
    until: date | None = None,
    offline: bool = False,
) -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today()
    cutoff = min(until, today) if until is not None else today
    cutoff_str = cutoff.strftime(cfg.date_format)

    proper_nouns = prompts.proper_nouns if prompts else None
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None

    daily_excerpts, undated_refs, skipped_future = collect_fssp_excerpts(vindex, cutoff=cutoff, since=since)
    all_dates = sorted(daily_excerpts.keys())
    print(
        f"[FSSP] Режим: {'ОФЛАЙН (0 вызовов API)' if offline else 'ИИ + офлайн'} | отсечка: <= {cutoff_str} "
        f"(будущих проигнорировано: {skipped_future}) | дат: {len(all_dates)}",
        flush=True,
    )

    # Всегда запускаем детерминированный офлайн-экстрактор по явным номерам *-ИП
    raw_events: list[dict] = extract_fssp_events_offline(daily_excerpts, cutoff=cutoff, date_fmt=cfg.date_format)
    print(f"[FSSP] Офлайн-экстрактор выделил явных событий по номерам *-ИП: {len(raw_events)}", flush=True)

    had_errors = False
    if not offline:
        batches: list[tuple[list[date], str]] = []
        cur_d: list[date] = []
        cur_c: list[str] = []
        cur_l = 0
        for d in all_dates:
            d_str = d.strftime(cfg.date_format)
            blk = f"=== {d_str} ===\n" + "\n".join(f"- {u}" for u in daily_excerpts[d])
            if cur_c and (cur_l + len(blk) > MAX_BATCH_CHARS or len(cur_d) >= MAX_BATCH_DATES):
                batches.append((cur_d, "\n\n".join(cur_c)))
                cur_d, cur_c, cur_l = [], [], 0
            cur_d.append(d)
            cur_c.append(blk)
            cur_l += len(blk)
        if cur_c:
            batches.append((cur_d, "\n\n".join(cur_c)))

        cache = _load_fssp_cache(reset_cache=reset_cache, cutoff=cutoff, date_fmt=cfg.date_format)
        sys_prompt = f"""
Ты - точный юридический аналитик и архивариус реестра исполнительных производств (ФССП) в Obsidian.
Извлеки из переданных материалов (строго по датам не позже {cutoff_str}) ВСЕ реальные факты по ИП:
номер ИП, дату образования (opened_date), дату события (event_date <= {cutoff_str}), взыскателя, сумму, статус, отдел ФССП, наложенные и снятые меры и все затронутые банки.
СТРОГО ИГНОРИРУЙ планы, намерения и задачи («проконтролировать», «выяснить», «запросить», строки с [ ]): КАТЕГОРИЧЕСКИ ИГНОРИРУЙ любые Кайдзен/SDCA-выводы (Сдвиг +1%, Гэмба, Потери Муда/Мура/Мури, Пока-ёкэ, 5 Почему): в карточку ИП попадают ТОЛЬКО свершившиеся юридические события, факты, постановления, суммы, банки, меры и статистика. Не выдумывай отсутствующие данные. Без длинных тире и без двойных двоеточий.
""".strip()

        gemini = create_gemini_client(cfg)
        for b_idx, (b_dates, b_text) in enumerate(batches, start=1):
            b_hash = hashlib.sha256(b_text.encode("utf-8")).hexdigest()[:16]
            d_from, d_to = b_dates[0].strftime(cfg.date_format), b_dates[-1].strftime(cfg.date_format)
            if b_hash in cache["batches"]:
                evs = cache["batches"][b_hash]
                print(f"  [ФССП-ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} [кэш: {len(evs)} соб.]", flush=True)
            else:
                print(f"  [ФССП-ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} -> анализ Gemini...", flush=True)
                try:
                    out = call_gemini_structured(
                        gemini,
                        cfg,
                        sys_prompt,
                        [f"Извлеки события по ИП за {d_from} - {d_to} (<= {cutoff_str}):\n\n{b_text}"],
                        FsspBatchExtraction,
                    )
                except FatalGeminiError:
                    raise
                except Exception as exc:
                    had_errors = True
                    log.error("[FSSP] Ошибка пакета %d: %s", b_idx, exc)
                    print(f"  [ОШИБКА] Пакет {b_idx}: {exc}", flush=True)
                    break
                evs = [e.model_dump() for e in out.events]
                cache["batches"][b_hash] = evs
                _save_fssp_cache(cache)
            raw_events.extend([e for e in evs if not FSSP_KAIZEN_RE.search(str(e))])

        if had_errors:
            return {"had_errors": True}

    cases = consolidate_fssp_cases(raw_events, cutoff=cutoff, date_fmt=cfg.date_format)
    atomic_write_text(
        FSSP_LEDGER_PATH,
        json.dumps({"updated": cutoff_str, "cases_count": len(cases), "cases": cases}, ensure_ascii=False, indent=2) + "\n",
    )

    hub_path = _resolve_fssp_hub_path(cfg, vindex)
    hub_stem = hub_path.stem
    cards_written: list[str] = []

    if apply and cases:
        # Проход 1: гарантируем наличие файлов всех карточек ИП/СД на диске ДО построения свежего индекса
        card_paths: dict[str, Path] = {}
        for c in cases:
            cp = _resolve_ip_card_path(cfg, vindex, hub_path, c["note_stem"])
            card_paths[c["case_key"]] = cp
            if not cp.exists():
                atomic_write_text(cp, f"[[{hub_stem}]]\n")

        # Проход 2: перестраиваем индекс и EntityLinker уже со ВСЕМИ 100% карточек -ИП и -СД
        vindex_fresh = FullVaultIndex.build(cfg)
        if prompts and prompts.link_blacklist:
            vindex_fresh.apply_blacklist(prompts.link_blacklist)
        linker_fresh = EntityLinker(vindex_fresh, prompts) if cfg.enable_auto_entity_links else None

        # Проход 3: рендерим и записываем все карточки ИП/СД уже со свежим linker_fresh
        for c in cases:
            card_path = card_paths[c["case_key"]]
            card_md = render_single_ip_card_markdown(c, hub_stem, vindex_fresh, linker_fresh, proper_nouns, ref_date=cutoff)
            if card_path.exists():
                backup_file(card_path, tag="fssp_card")
            atomic_write_text(card_path, card_md)
            cards_written.append(card_path.name)

        # 2. Обновляем хаб «исполнительные производства.md» (кликабельные ссылки + сводная таблица)
        hub_md = render_fssp_hub_markdown(cases, vindex_fresh, linker_fresh, proper_nouns, ref_date=cutoff)
        if hub_path.exists():
            backup_file(hub_path, tag="fssp_hub_tree")
        atomic_write_text(hub_path, hub_md)

        legal_hub = vindex_fresh.find_note("Мои правовые и судебные дела")
        if legal_hub and legal_hub.exists() and legal_hub.resolve() != hub_path.resolve():
            hub_raw = legal_hub.read_text(encoding="utf-8-sig", errors="ignore")
            if f"[[{hub_stem}]]".lower() not in hub_raw.lower():
                backup_file(legal_hub, tag="fssp_hub_link")
                atomic_write_text(legal_hub, hub_raw.rstrip() + f"\n\n[[{hub_stem}]]\n")
        log.info("[FSSP] Древовидный реестр обновлён: хаб %s + %d карточек ИП", hub_path.name, len(cards_written))

    summary_lines = [
        f"⚖️ Древовидный реестр ИП (ФССП) обновлён на {cutoff_str}:",
        f"– хаб: {hub_path.relative_to(cfg.vault_root)} | карточек ИП: {len(cases)} (записано: {len(cards_written)})",
    ]
    for c in cases[:12]:
        summary_lines.append(f"  – [[{c['note_stem']}]] | {c['status']} | {_fmt_rub(c['amount_rub'])} | изм. {c['last_changed_date']}")
    rep_txt = "\n".join(summary_lines)
    atomic_write_text(FSSP_REPORT_PATH, rep_txt + "\n")
    print(rep_txt, flush=True)

    return {
        "had_errors": False,
        "cases_count": len(cases),
        "cards_written": len(cards_written),
        "hub_path": str(hub_path),
        "summary": rep_txt,
    }
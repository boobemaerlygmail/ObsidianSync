from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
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
    norm_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
AUDIT_STATE_PATH = HANDOFF_DIR / "car_audit_state.json"
AUDIT_REPORT_PATH = HANDOFF_DIR / "car_audit_report.md"
from bricks.storage_paths import TMP_PREVIEWS_DIR
PREVIEW_DIR = TMP_PREVIEWS_DIR / "car_audit_preview"

MONTH_NAME_TO_NUM = {norm_key(v): k for k, v in MONTHS_RU.items()}
YEAR_LINE_RE = re.compile(r"^(20\d{2})\s*$")
MONTH_LINE_RE = re.compile(r"^\t([А-Яа-яЁё]+)\s*$")
TREE_DATE_RE = re.compile(r"^\t{2,}(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.*)$")
FLAT_DATE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.*)$")
HUB_LINK_LINE_RE = re.compile(r"^\s*\[\[([^\]|]+)(?:\|[^\]]+)?\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
DATE_ONLY_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
ANY_DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
SECTION_MARKER_RE = re.compile(
    r"^(?:\*\*)?(?:ГРУППА\s+[А-ЯA-Z0-9]|По состоянию на\s+)",
    flags=re.IGNORECASE,
)

CAR_DAILY_RE = re.compile(
    r"\b(?:машин\w*|автомобил\w*|аккор\w*|шистов\w*|спектр\w*|тормоз\w*|глушител\w*|бампер\w*|"
    r"антифриз\w*|двигател\w*|мотор\w*|грм|бензонасос\w*|аккумулятор\w*|подвеск\w*|"
    r"ходов\w*|коробк\w*\s+передач|акпп|мкпп|замен\w*\s+масл\w*|масл\w*\s+(?:в\s+двиг|мотор|аккор|доли)|"
    r"фильтр\w*\s+(?:маслян|воздушн|салонн|топливн)|пробег\w*|шиномонтаж\w*|"
    r"колес\w*|резин\w*|сход[- ]?развал|развал[/-]?схожден\w*|колодк\w*|суппорт\w*|стойк\w*|амортизатор\w*|"
    r"свеч\w*\s+зажиган|высоковольт\w*\s+провод\w*|подушк\w*\s+двиг|печк\w*|фары|линз\w*|автосервис\w*|"
    r"техосмотр\w*|осаго|каско|автомойк\w*|домкрат\w*)\b",
    flags=re.IGNORECASE,
)
CAR_LINK_RE = re.compile(
    r"\[\[(?:[^\]|]*/)?(?:машин|Автосервис|Требуется сделать в машине|обслуживание машины|"
    r"Характеристики моей машины|Бензонасос|ГРМ|Игорь Шистов|Спектр)(?:\|[^\]]*)?\]\]",
    flags=re.IGNORECASE,
)

# CAR_AUDIT_PURITY_V2: строгий запрет Кайдзен/SDCA, чистых заправок (Бенз), неавтомобильных тем Итоги и мысли и бытовых ловушек
CAR_KAIZEN_SKIP_RE = re.compile(
    r"(?:сдвиг\s*\+1%|гэмба|потери\s*(?:\([^)]*(?:муда|мура|мури)[^)]*\)|(?:муда|мура|мури)(?:\s*/\s*(?:муда|мура|мури))*)|"
    r"пока-ёк[эе]|5\s*почему|первопричина\s*\(5|вектор к целям|(?:^|\b)(?:\[\[)?стандарт(?:\|[^\]]+)?(?:\]\])?\s*\(sdca\)|\(sdca\))",
    flags=re.IGNORECASE,
)
CAR_PURE_FUEL_RE = re.compile(
    r"(?:заправк\w*|заправил\w*|\bазс\b|\bаи-?9[258]\b|g-drive|95-?го\s+бенз|в\s+бак\s+вошл\w*|невошедш\w*\s+бенз|заказывал\s+\d+\s*л\b)",
    flags=re.IGNORECASE,
)
CAR_NON_FUEL_WORK_RE = re.compile(
    r"(?:масл\w*|антифриз\w*|тормозн\w*|омывател\w*|автосервис\w*|шистов\w*|замен\w*|ремонт\w*|стойк\w*|подвеск\w*|мойк\w*|вымыт\w*|коррози\w*|расход\s+\d+(?:[.,]\d+)?\s*л/100)",
    flags=re.IGNORECASE,
)
CAR_NON_CAR_FALSE_RE = re.compile(
    r"\b(?:шуруповерт\w*|дрел\w*|перфоратор\w*|ассистент\w*|логов|конфигурац\w*|пазух\w*|кашл\w*|иммунит\w*|pro-аккаунт\w*|йогурт\w*|обед\w*)\b",
    flags=re.IGNORECASE,
)
CAR_SKIP_EXTRA_SECS = (
    "вектор к целям", "ключевые инсайты", "сводка изменений", "уведомления", "журнал результатов", "кайдзен", "исчерпывающий ответ",
)
CAR_THEME_HEADER_RE = re.compile(r"^\*\*(?:\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|([^*]+))\*\*\s*:?\s*$")
CAR_NON_CAR_THEMES = ("мой дом", "архитектор", "пзго", "финансовый учет", "тело и режим", "физическое тело", "окружение и семья", "право")


def _is_pure_fuel_car_line(text: str) -> bool:
    return bool(CAR_PURE_FUEL_RE.search(text or '')) and not bool(CAR_NON_FUEL_WORK_RE.search(text or ''))


TARGET_SPECS = (
    ("mashin", "машин", Path("Обучение") / "На обработку" / "машин.md"),
    ("autoservice", "Автосервис", Path("Обучение") / "На обработку" / "Автосервис.md"),
    ("car_todo", "Требуется сделать в машине", Path("Обучение") / "На обработку" / "Требуется сделать в машине.md"),
)

MAX_BATCH_CHARS = 14000
MAX_BATCH_DATES = 15


class CarDateRecord(BaseModel):
    date_str: str = Field(description="Точная дата события строго дд.мм.гггг из исходного текста (не позже сегодняшней даты)")
    target: Literal["mashin", "autoservice", "car_todo"] = Field(
        description="mashin - история машины, пробег, поездки, мойка, ремонты, замены расходников, наблюдения (БЕЗ заправок - они в Бенз.md, и БЕЗ Кайдзен/SDCA-выводов); autoservice - визиты в СТО/к мастерам, диагностика, расценки, рекомендации; car_todo - выявленные дефекты, поломки, планы ремонта и покупок запчастей"
    )
    text: str = Field(
        description="Содержательный факт со всеми цифрами (пробег, суммы, артикулы, марки, названия сервисов и мастеров), без даты в начале, без длинного тире и без двойных двоеточий"
    )


class CarBatchExtraction(BaseModel):
    records: list[CarDateRecord] = Field(
        default_factory=list,
        description="Все факты по автомобилю из переданных дат (игнорировать неавтомобильные совпадения вроде шуруповерта или продуктов)",
    )


class TableRowAdd(BaseModel):
    table_id: str = Field(description="Точный идентификатор таблицы (T1, T2...)")
    cells: list[str] = Field(
        description="Ячейки новой строки строго в том же количестве и порядке столбцов, что в заголовке таблицы; даты строго дд.мм.гггг"
    )


class CarTableUpdates(BaseModel):
    rows_to_add: list[TableRowAdd] = Field(
        default_factory=list,
        description="Только недостающие строки для заполнения существующих таблиц без дублирования уже имеющихся строк",
    )


@dataclass
class MarkdownTable:
    table_id: str
    section_title: str
    start_line: int
    end_line: int
    columns: list[str]
    header_line: str
    separator_line: str
    rows: list[list[str]]


@dataclass
class ParsedCarNote:
    frontmatter: str
    hub_links: list[str] = field(default_factory=list)
    dated_entries: list[tuple[date, str]] = field(default_factory=list)
    tail_lines: list[str] = field(default_factory=list)
    raw_text: str = ""


def _split_table_cells(row_line: str) -> list[str]:
    s = row_line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def find_markdown_tables(text: str) -> list[MarkdownTable]:
    lines = text.splitlines()
    tables: list[MarkdownTable] = []
    in_fence = False
    cur_section = ""
    idx = 0
    seq = 1
    while idx < len(lines):
        line = lines[idx]
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            idx += 1
            continue
        if in_fence:
            idx += 1
            continue
        hm = HEADING_RE.match(line)
        if hm:
            cur_section = hm.group(2).strip()
            idx += 1
            continue
        if SECTION_MARKER_RE.match(line.strip()):
            cur_section = line.strip()
        if "|" in line and (idx + 1) < len(lines) and TABLE_SEP_RE.match(lines[idx + 1]):
            cols = _split_table_cells(line)
            if len(cols) >= 2:
                start_ln = idx
                sep_ln = lines[idx + 1]
                rows: list[list[str]] = []
                scan = idx + 2
                while scan < len(lines):
                    cur = lines[scan]
                    if not cur.strip() or cur.lstrip().startswith(FENCE) or HEADING_RE.match(cur) or "|" not in cur:
                        break
                    rows.append(_split_table_cells(cur))
                    scan += 1
                tables.append(
                    MarkdownTable(
                        table_id=f"T{seq}",
                        section_title=cur_section,
                        start_line=start_ln,
                        end_line=scan,
                        columns=cols,
                        header_line=line,
                        separator_line=sep_ln,
                        rows=rows,
                    )
                )
                seq += 1
                idx = scan
                continue
        idx += 1
    return tables


def _is_hub_link(line: str) -> bool:
    m = HUB_LINK_LINE_RE.match(line)
    if not m:
        return False
    inner = m.group(1).strip()
    return not bool(DATE_ONLY_RE.match(inner))


def parse_car_note(raw_text: str, date_fmt: str = "%d.%m.%Y") -> ParsedCarNote:
    fm, body = split_frontmatter(raw_text)
    tables = find_markdown_tables(body)
    table_lines: set[int] = set()
    for t in tables:
        for ln in range(t.start_line, t.end_line):
            table_lines.add(ln)

    lines = body.splitlines()
    hub_links: list[str] = []
    seen_hubs: set[str] = set()
    dated_entries: list[tuple[date, str]] = []
    tail_lines: list[str] = []

    in_fence = False
    in_tail_zone = False
    cur_year: int | None = None

    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            in_tail_zone = True
            tail_lines.append(line)
            idx += 1
            continue
        if in_fence or idx in table_lines:
            in_tail_zone = True
            tail_lines.append(line)
            idx += 1
            continue

        stripped = line.strip()
        if not stripped:
            if in_tail_zone:
                tail_lines.append("")
            idx += 1
            continue

        if not in_tail_zone and idx < 25 and _is_hub_link(line):
            clean_hub = stripped.rstrip(".")
            hk = norm_key(clean_hub)
            if hk not in seen_hubs:
                seen_hubs.add(hk)
                hub_links.append(clean_hub)
            idx += 1
            continue

        ym = YEAR_LINE_RE.match(line)
        if not in_tail_zone and ym:
            cur_year = int(ym.group(1))
            idx += 1
            continue

        mm = MONTH_LINE_RE.match(line)
        if not in_tail_zone and cur_year is not None and mm and norm_key(mm.group(1)) in MONTH_NAME_TO_NUM:
            idx += 1
            continue

        tm = TREE_DATE_RE.match(line)
        if tm and not line.lstrip().startswith("|"):
            d_raw = tm.group(1) or tm.group(2)
            dt = parse_note_date(d_raw, date_fmt)
            if dt is not None:
                parts = [tm.group(3).strip()] if tm.group(3).strip() else []
                scan = idx + 1
                while scan < len(lines):
                    nxt = lines[scan]
                    if scan in table_lines or not nxt.strip() or nxt.lstrip().startswith(FENCE):
                        break
                    if TREE_DATE_RE.match(nxt) or FLAT_DATE_RE.match(nxt) or YEAR_LINE_RE.match(nxt) or MONTH_LINE_RE.match(nxt):
                        break
                    if nxt.startswith("\t\t\t") or nxt.startswith("      "):
                        parts.append(nxt.strip())
                        scan += 1
                        continue
                    break
                joined = " ".join(p for p in parts if p).strip()
                if joined:
                    dated_entries.append((dt, joined))
                idx = scan
                continue

        fm_d = FLAT_DATE_RE.match(line)
        if fm_d and not line.startswith(("\t", "  ")) and not line.lstrip().startswith("|"):
            d_raw = fm_d.group(1) or fm_d.group(2)
            dt = parse_note_date(d_raw, date_fmt)
            if dt is not None:
                parts = [fm_d.group(3).strip()] if fm_d.group(3).strip() else []
                scan = idx + 1
                while scan < len(lines):
                    nxt = lines[scan]
                    if scan in table_lines or not nxt.strip() or nxt.lstrip().startswith(FENCE):
                        break
                    if (
                        FLAT_DATE_RE.match(nxt)
                        or TREE_DATE_RE.match(nxt)
                        or HEADING_RE.match(nxt)
                        or SECTION_MARKER_RE.match(nxt.strip())
                        or YEAR_LINE_RE.match(nxt)
                    ):
                        break
                    if nxt.startswith(("\t", "  ")) or not parts:
                        parts.append(nxt.strip())
                        scan += 1
                        continue
                    break
                joined = " ".join(p for p in parts if p).strip()
                if joined:
                    dated_entries.append((dt, joined))
                idx = scan
                continue

        in_tail_zone = True
        tail_lines.append(line)
        idx += 1

    while tail_lines and not tail_lines[0].strip():
        tail_lines.pop(0)
    while tail_lines and not tail_lines[-1].strip():
        tail_lines.pop()

    return ParsedCarNote(
        frontmatter=fm,
        hub_links=hub_links,
        dated_entries=dated_entries,
        tail_lines=tail_lines,
        raw_text=raw_text,
    )


def _is_similar_entry(candidate: str, existing_list: list[str]) -> int | None:
    dk = norm_dedup_key(candidate)
    if not dk:
        return 0
    cand_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), candidate)
    cand_stems = {st for st in _ru_stem_sig(cand_plain) if len(st) >= 4}
    for idx, prev in enumerate(existing_list):
        pdk = norm_dedup_key(prev)
        if dk == pdk or (len(dk) >= 14 and (dk in pdk or pdk in dk)):
            return idx
        if cand_stems:
            prev_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), prev)
            prev_stems = {st for st in _ru_stem_sig(prev_plain) if len(st) >= 4}
            if prev_stems:
                overlap = len(cand_stems & prev_stems) / min(len(cand_stems), len(prev_stems))
                if overlap >= 0.58:
                    return idx
    return None


def merge_entries_by_date(
    existing: list[tuple[date, str]],
    incoming: list[tuple[date, str]],
    cutoff: date | None = None,
) -> dict[date, list[str]]:
    max_dt = cutoff if cutoff is not None else date.today()
    merged: dict[date, list[str]] = defaultdict(list)
    for dt, txt in existing:
        if dt > max_dt:
            continue
        clean = txt.strip()
        if not clean:
            continue
        hit = _is_similar_entry(clean, merged[dt])
        if hit is None:
            merged[dt].append(clean)
        elif len(clean) > len(merged[dt][hit]):
            merged[dt][hit] = clean

    for dt, txt in incoming:
        if dt > max_dt:
            continue
        clean = txt.strip()
        if not clean or CAR_KAIZEN_SKIP_RE.search(clean) or _is_pure_fuel_car_line(clean):
            continue
        if CAR_NON_CAR_FALSE_RE.search(clean) and 'пробег' not in clean.lower() and 'шистов' not in clean.lower():
            continue
        hit = _is_similar_entry(clean, merged[dt])
        if hit is None:
            merged[dt].append(clean)
        elif len(clean) > len(merged[dt][hit]) + 35:
            merged[dt][hit] = clean
    return merged


def render_tree_block(by_date: dict[date, list[str]], date_fmt: str = "%d.%m.%Y") -> str:
    if not by_date:
        return ""
    grouped: dict[int, dict[int, list[tuple[date, str]]]] = defaultdict(lambda: defaultdict(list))
    for dt, items in by_date.items():
        for txt in items:
            grouped[dt.year][dt.month].append((dt, txt))

    out: list[str] = []
    for year in sorted(grouped.keys(), reverse=True):
        out.append(str(year))
        for month in sorted(grouped[year].keys(), reverse=True):
            out.append(f"\t{MONTHS_RU.get(month, '').capitalize()}")
            month_items = sorted(grouped[year][month], key=lambda pair: pair[0], reverse=True)
            for dt, txt in month_items:
                out.append(f"\t\t[[{dt.strftime(date_fmt)}]] {txt}")
    return "\n".join(out)


def render_car_note(parsed: ParsedCarNote, merged_by_date: dict[date, list[str]], date_fmt: str = "%d.%m.%Y") -> str:
    sections: list[str] = []
    if parsed.hub_links:
        sections.append("\n".join(parsed.hub_links))
    tree_md = render_tree_block(merged_by_date, date_fmt=date_fmt)
    if tree_md:
        sections.append(tree_md)
    if parsed.tail_lines:
        sections.append("\n".join(parsed.tail_lines).strip())
    body = "\n\n".join(s for s in sections if s and s.strip()).rstrip() + "\n"
    return (parsed.frontmatter + body) if parsed.frontmatter else body


def collect_daily_car_excerpts(
    vindex: FullVaultIndex,
    since: date | None = None,
    until: date | None = None,
) -> tuple[dict[date, list[str]], int]:
    today = date.today()
    cutoff = min(until, today) if until is not None else today
    excerpts: dict[date, list[str]] = {}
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

        units: list[str] = []
        in_fence = False
        skip_sec = False
        in_non_car_theme = False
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
                skip_sec = any(k in h_low for k in ("приоритетные задачи", "задачи и планы", "корректировка плана", "невыполненн", "контроль", "отложен")) or any(k in h_low for k in CAR_SKIP_EXTRA_SECS)
                in_non_car_theme = False
                idx += 1
                continue
            if skip_sec or not ln.strip() or re.match(r'^\s*(?:[-*•–]|\d+\.)?\s*\[[ xX/\-]\]\s*', ln):
                idx += 1
                continue
            tm_hdr = CAR_THEME_HEADER_RE.match(ln.strip())
            if tm_hdr:
                th_txt = ' '.join(x for x in tm_hdr.groups() if x).lower()
                in_non_car_theme = any(nt in th_txt for nt in CAR_NON_CAR_THEMES) and ('машин' not in th_txt)
                idx += 1
                continue
            block = [ln.strip()]
            scan = idx + 1
            if re.match(r'^\s*(?:[-*]|\d+\.)\s+', ln):
                base_indent = len(ln) - len(ln.lstrip())
                while scan < len(lines):
                    nxt = lines[scan]
                    if not nxt.strip() or nxt.lstrip().startswith(FENCE) or HEADING_RE.match(nxt):
                        break
                    if (len(nxt) - len(nxt.lstrip())) > base_indent:
                        block.append(nxt.strip())
                        scan += 1
                        continue
                    break
            unit_text = " ".join(block).strip()
            _allow_unit = bool(unit_text) and not CAR_KAIZEN_SKIP_RE.search(unit_text) and not _is_pure_fuel_car_line(unit_text)
            if _allow_unit and in_non_car_theme:
                _allow_unit = bool(CAR_LINK_RE.search(unit_text)) or bool(re.search(r'\bпробег\s+\d', unit_text, re.I))
            if _allow_unit and CAR_NON_CAR_FALSE_RE.search(unit_text) and 'шистов' not in unit_text.lower() and 'пробег' not in unit_text.lower():
                _allow_unit = False
            if _allow_unit and (CAR_DAILY_RE.search(unit_text) or CAR_LINK_RE.search(unit_text)):
                units.append(unit_text)
            idx = scan

        if units:
            seen_u: set[str] = set()
            deduped: list[str] = []
            for u in units:
                dk = norm_dedup_key(u)
                if dk and dk not in seen_u:
                    seen_u.add(dk)
                    deduped.append(u)
            if deduped:
                excerpts[day] = deduped
    return excerpts, skipped_future


def _load_audit_cache(reset_cache: bool, cutoff: date, date_fmt: str) -> dict:
    empty = {"schema_version": 2, "batches": {}}
    if reset_cache or not AUDIT_STATE_PATH.exists():
        return empty
    try:
        raw = AUDIT_STATE_PATH.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return empty
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("batches"), dict):
            return empty
        clean_batches: dict = {}
        purged = 0
        for bh, recs in data["batches"].items():
            if not isinstance(recs, list):
                continue
            has_future = False
            for r in recs:
                d_val = parse_note_date(str((r or {}).get("date_str") or "").strip(), date_fmt)
                if d_val is not None and d_val > cutoff:
                    has_future = True
                    break
            if has_future:
                purged += 1
            else:
                clean_batches[bh] = recs
        if purged:
            log.info("[CAR_AUDIT] Удалено из кэша пакетов с будущими датами: %d", purged)
        return {"schema_version": 2, "batches": clean_batches}
    except (OSError, json.JSONDecodeError, ValueError):
        backup_file(AUDIT_STATE_PATH, tag="car_audit_state_corrupt")
    return empty


def _save_audit_cache(cache: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(AUDIT_STATE_PATH, json.dumps(cache, ensure_ascii=False, indent=2) + "\n")


def _build_batch_prompt(vault_catalog: str, cutoff_str: str) -> str:
    return f"""
Ты - точный технический аналитик и архивариус истории обслуживания автомобиля владельца в Obsidian.
Тебе передан хронологический пакет записей строго по наступившим датам (не позже {cutoff_str}).

{vault_catalog}

Строгие правила извлечения в JSON CarBatchExtraction:
1. Извлекай ТОЛЬКО факты, реально относящиеся к автомобилю владельца, с датой не позже {cutoff_str}. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО возвращать даты позже {cutoff_str}.
2. СТРОГО ИГНОРИРУЙ: (а) бытовые и неавтомобильные совпадения (аккумулятор шуруповерта, ассистент/логи, здоровье/пазуха/кашель, обед/йогурты, Pro-аккаунт Google, ремонт дома); (б) чистые заправки топливом (они ведутся отдельно в Бенз.md); (в) любые Кайдзен/SDCA-выводы (Сдвиг +1%, Гэмба, Потери Муда/Мура/Мури, Пока-ёкэ, 5 Почему). НЕ ставь префикс 'Машина:' в начале текста.
3. Разноси факты по трем целевым категориям:
   - target="mashin": пробег, самостоятельные работы и ремонты, замены расходников (масло, фильтры, свечи, провода, резина), поездки и мойку (СТРОГО БЕЗ заправок - они ведутся в Бенз.md), наблюдения за двигателем/ходовкой/тормозами, эксплуатация;
   - target="autoservice": визиты на СТО и к мастерам (Игорь Шистов, Спектр и др.), диагностика, выполненные в сервисе работы, суммы оплаты, рекомендации мастеров;
   - target="car_todo": выявленные поломки, дефекты, шумы, течи, что требуется купить, проверить или отремонтировать (включая сломанный инструмент/домкрат для машины).
4. Если одно событие относится к двум заметкам (например, визит к мастеру, где сделали ремонт и выявили новый дефект), создавай отдельные записи для соответствующих target с точной датой дд.мм.гггг.
5. Сохраняй ВСЕ цифры: пробег (км), суммы (руб.), марки, артикулы запчастей, названия сервисов и имена мастеров. Не придумывай отсутствующие факты и не ставь дату в начале поля text.
6. Без длинных тире (только дефис " - "), без двойных двоеточий, после двоеточия со строчной буквы (кроме имен собственных и аббревиатур).
""".strip()


def _polish_new_record(text: str, vindex: FullVaultIndex, linker: EntityLinker | None, proper_nouns: set[str] | None, date_str: str) -> str:
    cleaned = clean_typography(text)
    cleaned = re.sub(rf"^(?:\[\[{re.escape(date_str)}\]\]|{re.escape(date_str)})\s*[-–:]?\s*", "", cleaned).strip()
    cleaned = re.sub(r"^(?:\[\[[^\]|]+\|(?:машин\w*|автомобил\w*)\]\]|\[\[(?:машин\w*|автомобил\w*)\]\]|(?:машин\w*|автомобил\w*))\s*:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)


def _fill_tables_in_text(
    gemini,
    cfg: Config,
    vindex: FullVaultIndex,
    note_label: str,
    note_text: str,
    context_records: list[tuple[date, str]],
    proper_nouns: set[str] | None,
    cutoff: date,
) -> tuple[str, int]:
    tables = find_markdown_tables(note_text)
    safe_records = [(dt, txt) for dt, txt in context_records if dt <= cutoff]
    if not tables or not safe_records:
        return note_text, 0

    cutoff_str = cutoff.strftime(cfg.date_format)
    tbl_desc: list[str] = []
    for t in tables:
        sample = [" | ".join(r) for r in t.rows[-12:]]
        tbl_desc.append(
            f"Таблица {t.table_id} (раздел: {t.section_title or 'без заголовка'}, столбцов: {len(t.columns)}):\n"
            f"Заголовок: {' | '.join(t.columns)}\n"
            + ("Последние строки:\n" + "\n".join(sample) if sample else "Строк данных пока нет.")
        )

    rec_lines = [f"[[{dt.strftime(cfg.date_format)}]] {txt}" for dt, txt in sorted(safe_records, key=lambda x: x[0])]
    rec_blob = "\n".join(rec_lines)[-28000:]

    sys_prompt = (
        f"Ты - точный технический аналитик, заполняющий Markdown-таблицы по обслуживанию автомобиля строго по фактам до {cutoff_str}.\n"
        "Правила JSON CarTableUpdates:\n"
        "1. Для каждой таблицы (T1, T2...) верни ТОЛЬКО недостающие строки, которых еще нет в таблице.\n"
        "2. В массиве cells должно быть СТРОГО столько элементов, сколько столбцов в заголовке этой таблицы.\n"
        f"3. Даты событий строго в формате дд.мм.гггг и не позже {cutoff_str}. Не используй символ '|' внутри ячеек, длинное тире и двойные двоеточия.\n"
        "4. Если новых строк для таблицы нет, не добавляй ничего."
    )
    user_msg = (
        f"Заметка: {note_label}\n\n"
        + "\n\n".join(tbl_desc)
        + "\n\nХронологические факты по машине:\n"
        + rec_blob
    )

    out = call_gemini_structured(gemini, cfg, sys_prompt, [user_msg], CarTableUpdates)
    if not out.rows_to_add:
        return note_text, 0

    tmap = {t.table_id: t for t in tables}
    inserts_by_tid: dict[str, list[str]] = defaultdict(list)

    for row_add in out.rows_to_add:
        tbl = tmap.get((row_add.table_id or "").strip().upper())
        if not tbl:
            continue
        if len(row_add.cells) != len(tbl.columns):
            log.warning("Пропуск строки таблицы %s в %s: несовпадение числа столбцов (%d != %d)", tbl.table_id, note_label, len(row_add.cells), len(tbl.columns))
            continue

        # Детерминированная защита от будущей даты в столбце даты
        if tbl.columns and "дат" in tbl.columns[0].lower():
            m_d = ANY_DATE_RE.search(str(row_add.cells[0] or ""))
            if m_d:
                dt_cell = parse_note_date(m_d.group(1), cfg.date_format)
                if dt_cell is not None and dt_cell > cutoff:
                    log.warning("Отброшена строка таблицы %s с датой из будущего (%s > %s)", tbl.table_id, m_d.group(1), cutoff_str)
                    continue

        clean_cells = []
        for c in row_add.cells:
            cc = clean_typography(str(c or "").replace("|", "/").replace("\n", " "))
            cc = enforce_lowercase_after_colon(vindex.reconcile_wikilinks(cc), extra_proper=proper_nouns)
            clean_cells.append(cc)
        cand_key = norm_dedup_key(" ".join(clean_cells))
        if not cand_key:
            continue
        existing_keys = {norm_dedup_key(" ".join(r)) for r in tbl.rows}
        if cand_key in existing_keys:
            continue
        tbl.rows.append(clean_cells)
        inserts_by_tid[tbl.table_id].append("| " + " | ".join(clean_cells) + " |")

    if not inserts_by_tid:
        return note_text, 0

    lines = note_text.splitlines()
    added_total = 0
    for tbl in sorted(tables, key=lambda x: x.end_line, reverse=True):
        new_rows = inserts_by_tid.get(tbl.table_id)
        if not new_rows:
            continue
        lines[tbl.end_line : tbl.end_line] = new_rows
        added_total += len(new_rows)

    return "\n".join(lines).rstrip() + "\n", added_total


def _validate_stop_loss(
    label: str,
    orig_parsed: ParsedCarNote,
    new_text: str,
    merged_by_date: dict[date, list[str]],
    cutoff: date | None = None,
) -> list[str]:
    max_dt = cutoff if cutoff is not None else date.today()
    errors: list[str] = []

    future_dates = sorted(dt for dt in merged_by_date.keys() if dt > max_dt)
    if future_dates:
        errors.append(
            f"обнаружены недопустимые даты из будущего ({len(future_dates)}): "
            + ", ".join(d.strftime("%d.%m.%Y") for d in future_dates[:5])
        )

    orig_dates = {dt for dt, _ in orig_parsed.dated_entries if dt <= max_dt}
    new_dates = set(merged_by_date.keys())
    missing_dates = sorted(orig_dates - new_dates)
    if missing_dates:
        errors.append(f"потеряны исходные даты ({len(missing_dates)}): {', '.join(d.strftime('%d.%m.%Y') for d in missing_dates[:5])}")

    for hub in orig_parsed.hub_links:
        if norm_key(hub) not in norm_key(new_text):
            errors.append(f"потеряна хаб-ссылка: {hub}")

    orig_tables = find_markdown_tables(orig_parsed.raw_text)
    new_tables = find_markdown_tables(new_text)
    if len(new_tables) < len(orig_tables):
        errors.append(f"уменьшилось число таблиц ({len(new_tables)} < {len(orig_tables)})")
    else:
        for ot, nt in zip(orig_tables, new_tables):
            if len(nt.columns) != len(ot.columns):
                errors.append(f"изменено число столбцов в {ot.table_id} ({len(nt.columns)} != {len(ot.columns)})")
            if len(nt.rows) < len(ot.rows):
                errors.append(f"потеряны строки в {ot.table_id} ({len(nt.rows)} < {len(ot.rows)})")

    orig_compact = len(re.sub(r"\s+", "", orig_parsed.raw_text))
    new_compact = len(re.sub(r"\s+", "", new_text))
    if orig_compact > 100 and new_compact < int(orig_compact * 0.92):
        errors.append(f"аномальное сжатие текста ({new_compact} < 92% от {orig_compact})")
    return errors


def _resolve_target_path(cfg: Config, vindex: FullVaultIndex, stem: str, fallback_rel: Path) -> Path:
    found = vindex.find_note(stem)
    if found and found.exists():
        return found
    return cfg.vault_root / fallback_rel


def run_car_audit(
    cfg: Config,
    vindex: FullVaultIndex,
    prompts: PromptBundle | None = None,
    apply: bool = False,
    since: date | None = None,
    reset_cache: bool = False,
    until: date | None = None,
) -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    today = date.today()
    cutoff = min(until, today) if until is not None else today
    cutoff_str = cutoff.strftime(cfg.date_format)

    proper_nouns = prompts.proper_nouns if prompts else None
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None

    targets: dict[str, Path] = {}
    parsed_map: dict[str, ParsedCarNote] = {}
    for key, stem, rel in TARGET_SPECS:
        tpath = _resolve_target_path(cfg, vindex, stem, rel)
        targets[key] = tpath
        raw = tpath.read_text(encoding="utf-8-sig", errors="ignore") if tpath.exists() else ""
        parsed_map[key] = parse_car_note(raw, cfg.date_format)

    service_extra_path = vindex.find_note("обслуживание машины")
    service_extra_parsed = (
        parse_car_note(service_extra_path.read_text(encoding="utf-8-sig", errors="ignore"), cfg.date_format)
        if (service_extra_path and service_extra_path.exists())
        else None
    )

    daily_excerpts, skipped_future = collect_daily_car_excerpts(vindex, since=since, until=cutoff)

    existing_by_day_target: dict[date, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for key, pnote in parsed_map.items():
        for dt, txt in pnote.dated_entries:
            if dt <= cutoff and (since is None or dt >= since):
                existing_by_day_target[dt][key].append(txt)
    if service_extra_parsed:
        for dt, txt in service_extra_parsed.dated_entries:
            if dt <= cutoff and (since is None or dt >= since):
                existing_by_day_target[dt]["service_extra"].append(txt)

    all_dates = sorted(dt for dt in (set(daily_excerpts.keys()) | set(existing_by_day_target.keys())) if dt <= cutoff)
    log.info(
        "[CAR_AUDIT] Верхняя граница: %s (отброшено будущих дневников: %d) | дат к анализу: %d (дневников: %d, период: %s -> %s)",
        cutoff_str,
        skipped_future,
        len(all_dates),
        len(daily_excerpts),
        all_dates[0].strftime(cfg.date_format) if all_dates else "нет",
        all_dates[-1].strftime(cfg.date_format) if all_dates else "нет",
    )
    print(
        f"[CAR_AUDIT] Отсечка по дате: <= {cutoff_str} (будущих дневников проигнорировано: {skipped_future}) | дат к анализу: {len(all_dates)}",
        flush=True,
    )

    batches: list[tuple[list[date], str]] = []
    cur_dates: list[date] = []
    cur_chunks: list[str] = []
    cur_len = 0

    for dt in all_dates:
        d_str = dt.strftime(cfg.date_format)
        parts = [f"=== Дата: {d_str} ==="]
        if dt in daily_excerpts:
            parts.append("[Из ежедневной записи]:")
            parts.extend(f"- {x}" for x in daily_excerpts[dt])
        for k, lbl in (("mashin", "машин.md"), ("autoservice", "Автосервис.md"), ("car_todo", "Требуется сделать в машине.md"), ("service_extra", "обслуживание машины.md")):
            vals = existing_by_day_target[dt].get(k)
            if vals:
                parts.append(f"[Уже в {lbl}]:")
                parts.extend(f"- {x}" for x in vals)
        block = "\n".join(parts)
        if cur_chunks and (cur_len + len(block) > MAX_BATCH_CHARS or len(cur_dates) >= MAX_BATCH_DATES):
            batches.append((cur_dates, "\n\n".join(cur_chunks)))
            cur_dates, cur_chunks, cur_len = [], [], 0
        cur_dates.append(dt)
        cur_chunks.append(block)
        cur_len += len(block)

    if cur_chunks:
        batches.append((cur_dates, "\n\n".join(cur_chunks)))

    cache = _load_audit_cache(reset_cache=reset_cache, cutoff=cutoff, date_fmt=cfg.date_format)
    sys_prompt = _build_batch_prompt(vindex.format_catalog_section(limit=1500), cutoff_str=cutoff_str)
    gemini = create_gemini_client(cfg)

    extracted_by_target: dict[str, list[tuple[date, str]]] = defaultdict(list)
    cached_hits = 0
    dropped_future_records = 0
    had_errors = False

    for b_idx, (b_dates, b_text) in enumerate(batches, start=1):
        b_hash = hashlib.sha256(f"{cutoff_str}|{b_text}".encode("utf-8")).hexdigest()[:16]
        d_from = b_dates[0].strftime(cfg.date_format)
        d_to = b_dates[-1].strftime(cfg.date_format)

        if b_hash in cache["batches"]:
            raw_recs = cache["batches"][b_hash]
            cached_hits += 1
            print(f"  [ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} ({len(b_dates)} дн.) [кэш: {len(raw_recs)} записей]", flush=True)
        else:
            print(f"  [ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} ({len(b_dates)} дн.) -> запрос Gemini...", flush=True)
            try:
                out = call_gemini_structured(
                    gemini,
                    cfg,
                    sys_prompt,
                    [f"Разбери факты по автомобилю строго за период {d_from} - {d_to} (не позже {cutoff_str}):\n\n{b_text}"],
                    CarBatchExtraction,
                )
            except FatalGeminiError:
                raise
            except Exception as exc:
                had_errors = True
                log.error("[CAR_AUDIT] Ошибка пакета %d (%s - %s): %s", b_idx, d_from, d_to, exc)
                print(f"  [ОШИБКА] Пакет {b_idx} не обработан (кэш предыдущих пакетов сохранен): {exc}", flush=True)
                break
            raw_recs = [r.model_dump() for r in out.records]
            cache["batches"][b_hash] = raw_recs
            _save_audit_cache(cache)
            print(f"    -> получено {len(raw_recs)} записей", flush=True)

        for r in raw_recs:
            t_key = (r.get("target") or "").strip()
            d_raw = (r.get("date_str") or "").strip()
            txt = (r.get("text") or "").strip()
            if t_key not in targets or not d_raw or not txt:
                continue
            dt_val = parse_note_date(d_raw, cfg.date_format)
            if dt_val is None:
                continue
            if dt_val > cutoff:
                dropped_future_records += 1
                log.warning("[CAR_AUDIT] Отброшена запись из будущего (%s > %s): %s", d_raw, cutoff_str, txt[:80])
                continue
            polished = _polish_new_record(txt, vindex, linker, proper_nouns, d_raw)
            if polished:
                extracted_by_target[t_key].append((dt_val, polished))

    if had_errors:
        return {"had_errors": True, "batches_total": len(batches), "cached_hits": cached_hits}

    summary_lines: list[str] = [
        "---",
        "type: car-audit-report",
        f"date: {datetime.now().strftime('%d.%m.%Y')}",
        f"time: {datetime.now().strftime('%H:%M:%S')}",
        "---",
        "",
        f"# Отчет аудита данных по машине ({datetime.now().strftime('%d.%m.%Y %H:%M:%S')})",
        f"– режим: {'ПРИМЕНЕНИЕ (--apply)' if apply else 'ПРЕДПРОСМОТР (--dry-run)'}",
        f"– верхняя граница дат: <= {cutoff_str} (будущих дневников проигнорировано: {skipped_future}, отброшено записей из будущего: {dropped_future_records})",
        f"– обработано дат: {len(all_dates)} (пакетов: {len(batches)}, из кэша: {cached_hits})",
        "",
        "## Итоги по заметкам",
    ]
    stats_out: dict[str, dict] = {}
    all_consolidated_records: list[tuple[date, str]] = []

    for key, stem, _ in TARGET_SPECS:
        tpath = targets[key]
        parsed = parsed_map[key]
        merged = merge_entries_by_date(parsed.dated_entries, extracted_by_target.get(key, []), cutoff=cutoff)
        merged_flat = [(dt, txt) for dt, items in merged.items() for txt in items]
        all_consolidated_records.extend(merged_flat)

        candidate_text = render_car_note(parsed, merged, date_fmt=cfg.date_format)
        tables_before = len(find_markdown_tables(candidate_text))
        table_rows_added = 0
        if tables_before > 0:
            print(f"[CAR_AUDIT] Заполнение таблиц ({tables_before}) в {tpath.name}...", flush=True)
            candidate_text, table_rows_added = _fill_tables_in_text(
                gemini, cfg, vindex, tpath.name, candidate_text, merged_flat, proper_nouns, cutoff=cutoff
            )

        sl_errors = _validate_stop_loss(tpath.name, parsed, candidate_text, merged, cutoff=cutoff)
        orig_cnt = len(parsed.dated_entries)
        new_cnt = sum(len(v) for v in merged.values())
        backup_name = "нет"

        if sl_errors:
            had_errors = True
            prev_path = PREVIEW_DIR / tpath.name
            atomic_write_text(prev_path, candidate_text)
            status = f"STOP-LOSS (запись отменена, предпросмотр в {prev_path.name}): {'; '.join(sl_errors)}"
            log.error("[CAR_AUDIT] %s -> %s", tpath.name, status)
        elif apply:
            if not tpath.exists():
                status = "пропущен (запрещено создавать новые некалендарные файлы)"
                log.warning("[CAR_AUDIT] Пропущен несуществующий файл: %s", tpath)
            else:
                bkp = backup_file(tpath, tag="car_audit_orig")
                backup_name = bkp.name if bkp else "нет"
                atomic_write_text(tpath, candidate_text)
            status = f"обновлен (бэкап: {backup_name})"
            log.info("[CAR_AUDIT] Записан %s (было записей: %d -> стало: %d, строк таблиц: +%d)", tpath.name, orig_cnt, new_cnt, table_rows_added)
        else:
            prev_path = PREVIEW_DIR / tpath.name
            atomic_write_text(prev_path, candidate_text)
            status = f"предпросмотр сохранен в {prev_path.name}"

        stats_out[key] = {
            "path": str(tpath),
            "orig_entries": orig_cnt,
            "new_entries": new_cnt,
            "tables_count": tables_before,
            "table_rows_added": table_rows_added,
            "status": status,
        }
        summary_lines.append(
            f"– {tpath.name}: записей {orig_cnt} -> {new_cnt} | таблиц: {tables_before} (+{table_rows_added} строк) | статус: {status}"
        )
        print(f"– {tpath.name}: записей {orig_cnt} -> {new_cnt} | таблиц: {tables_before} (+{table_rows_added} строк) | {status}", flush=True)

    if service_extra_path and service_extra_path.exists():
        raw_srv = service_extra_path.read_text(encoding="utf-8-sig", errors="ignore")
        srv_tables = find_markdown_tables(raw_srv)
        if srv_tables:
            print(f"[CAR_AUDIT] Заполнение таблиц ({len(srv_tables)}) в {service_extra_path.name}...", flush=True)
            upd_srv, srv_added = _fill_tables_in_text(
                gemini, cfg, vindex, service_extra_path.name, raw_srv, all_consolidated_records, proper_nouns, cutoff=cutoff
            )
            if srv_added > 0 and apply:
                bkp = backup_file(service_extra_path, tag="car_audit_orig")
                atomic_write_text(service_extra_path, upd_srv)
                summary_lines.append(
                    f"– {service_extra_path.name}: таблиц {len(srv_tables)} (+{srv_added} строк) | обновлен (бэкап: {bkp.name if bkp else 'нет'})"
                )
            else:
                summary_lines.append(f"– {service_extra_path.name}: таблиц {len(srv_tables)} (+{srv_added} строк)")

    backup_file(AUDIT_REPORT_PATH, tag="car_audit_report")
    atomic_write_text(AUDIT_REPORT_PATH, "\n".join(summary_lines).rstrip() + "\n")
    print(f"[CAR_AUDIT] Подробный отчет: {AUDIT_REPORT_PATH}", flush=True)

    return {
        "had_errors": had_errors,
        "cutoff": cutoff_str,
        "skipped_future_daily": skipped_future,
        "dates_total": len(all_dates),
        "batches_total": len(batches),
        "targets": stats_out,
        "report_path": str(AUDIT_REPORT_PATH),
    }
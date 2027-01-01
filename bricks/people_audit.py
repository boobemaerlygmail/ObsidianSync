from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from bricks.audio_ai import FatalGeminiError, call_gemini_structured, create_gemini_client
from bricks.entity_linker import EntityLinker, _is_url_bookmark_note, _surname_base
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
    find_outside_fences,
    find_section_end,
    log,
    lowercase_leading_word,
    norm_dedup_key,
    norm_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
PEOPLE_STATE_PATH = HANDOFF_DIR / "people_audit_state.json"
PEOPLE_REPORT_PATH = HANDOFF_DIR / "people_audit_report.md"
from bricks.storage_paths import TMP_PREVIEWS_DIR
PEOPLE_PREVIEW_DIR = TMP_PREVIEWS_DIR / "people_audit_preview"

MONTH_NAME_TO_NUM = {norm_key(v): k for k, v in MONTHS_RU.items()}
YEAR_LINE_RE = re.compile(r"^(20\d{2})\s*$")
MONTH_LINE_RE = re.compile(r"^\t([А-Яа-яЁё]+)\s*$")
TREE_DATE_RE = re.compile(r"^\t{2,}(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.*)$")
FLAT_DATE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
DOSSIER_HEADING_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Краткое досье.*$", flags=re.IGNORECASE)

PERSON_DIR_NAMES = {"связи", "люди", "контакты", "персонажи"}
SKIP_DIR_PARTS = {"харада", "промпты", "шаблоны"}
SKIP_SYSTEM_STEM_RE = re.compile(
    r"^(?:\d{2}\.\d{2}\.\d{4}|Анализ\s|План\s+на\s|Неделя\s+с\s|Движение\s+финансов|Подведение\s+итогов|"
    r"Контроль и отложенные задачи$|Системные инструкции LEGO$|Без названия$|Дело\s|Требуется сделать|"
    r"обслуживание машины$|Характеристики моей машины$|Метрики ума|Цели на\s)",
    flags=re.IGNORECASE,
)

SURNAME_EXT_RE = re.compile(
    r"^[А-ЯЁ][а-яё]{2,}(?:ов|ев|ин|ын|ова|ева|ина|ский|цкий|ская|цкая|их|ых|ич|ко|ук|юк|як|ак)$"
)
FULL_NAME_RE = re.compile(
    r"^[А-ЯЁ][а-яё]{2,}(?:-[А-ЯЁа-яё]{2,})?\s+[А-ЯЁ][а-яё]{2,}(?:\s+[А-ЯЁ][а-яё]{2,}(?:ович|евич|ич|овна|евна|ична))?$"
)
PERSON_BODY_CUE_RE = re.compile(
    r"директор|собственник|учредитель|мастер|юрист|пристав|судья|коллег|партнер|адвокат|врач|логопед|"
    r"клиент|должник|истец|ответчик|подрядчик|знаком|друг|родственник|жена|сын|брат|отец|мать|начальник|"
    r"руководитель|инженер|менеджер|бухгалтер|инн\s*\d|егрюл|егрип|тел\.?|телефон|\+7\s*\d|89\d{2}|@",
    flags=re.IGNORECASE,
)

NON_PERSON_STEMS = {
    "архитектор", "пзго", "харада", "обсидиан", "телеграм", "гугл", "ганта", "екатеринбург",
    "москва", "россия", "тарассково", "тарасково", "бензин", "магазин", "спектр", "домкрат",
    "кузов", "остров", "вызов", "отзыв", "призыв", "улов", "договор", "витамин", "карантин",
    "термин", "логин", "саратов", "ростов", "киров", "тамбов", "псков", "балхаш", "казахстан",
    "первоуральск", "лесной", "туринск", "тагил", "свердловск", "кремль", "машин", "автосервис",
    "савчука", "мой дом", "физическое тело", "решения судов", "контроль", "сны", "отжимание",
    "пол", "зал", "планка", "подтягивания", "финансы", "коммунальные платежи", "фокус внимания",
    "мои правовые и судебные дела", "сохранение прожиточного минимума на пзго",
    "инструменты и усовершенствования", "бенз", "аккумулятор", "бензонасос", "грм", "звук",
    "обороты", "масло", "фильтр", "фильтры", "тормозная система", "подарок", "график", "список",
    "контакт", "проект", "процесс", "отчет", "рынок", "доход", "расход", "остаток", "налог",
    "архив", "материалы", "миграция", "водоканал", "банкротство", "подвал", "веранда", "крыша",
    "отношения и окружение", "автоматизация процесс", "выписка", "субсиди", "субсидия",
    "новоуральск", "нижний тагил", "санкт-петербург", "питер", "урал", "сибирь",
}

SKIP_DAILY_SECTIONS = (
    "приоритетные задачи", "задачи и планы", "корректировка плана", "план на",
    "невыполненн", "уведомления обработки", "контроль", "отложенные задачи",
    "сводка изменений", "исчерпывающий ответ",
)
# PEOPLE_KAIZEN_GUARD_V2: исключаем Вектор к целям/Инсайты и все Кайдзен/SDCA-строки из карточек людей
PEOPLE_SKIP_EXTRA_SECS = ("вектор к целям", "ключевые инсайты", "сводка изменений", "уведомления", "журнал результатов", "кайдзен", "исчерпывающий ответ")
PEOPLE_KAIZEN_RE = re.compile(r"(?:сдвиг\s*\+1%|гэмба|потери\s*(?:\([^)]*(?:муда|мура|мури)[^)]*\)|(?:муда|мура|мури)(?:\s*/\s*(?:муда|мура|мури))*)|пока-ёк[эе]|5\s*почему|первопричина\s*\(5|вектор к целям|(?:^|\b)(?:\[\[)?стандарт(?:\|[^\]]+)?(?:\]\])?\s*\(sdca\)|\(sdca\))", flags=re.IGNORECASE)

PLAN_TASK_LINE_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)?\s*\[[ xX/\-]\]\s*")
MAX_BATCH_CHARS = 15000
MAX_BATCH_DATES = 20


class PersonDateEntry(BaseModel):
    date_str: str = Field(description="Точная дата события строго дд.мм.гггг из источников (не позже сегодняшней даты)")
    text: str = Field(
        description="Содержательный факт, договоренность, поручение, сумма, дело, реквизиты или событие по этому человеку без даты в начале, без длинного тире и без двойных двоеточий"
    )


class PersonBatchExtraction(BaseModel):
    is_person: bool = Field(
        description="True если сущность реально является конкретным человеком/персонажем; False если это город, компания, предмет, документ или абстрактная тема"
    )
    dated_entries: list[PersonDateEntry] = Field(
        default_factory=list,
        description="Хронологические события и факты строго по этому человеку из переданных материалов (не позже сегодняшней даты)",
    )


class PersonDossierOutput(BaseModel):
    is_person: bool = Field(
        description="True если заметка действительно посвящена конкретному человеку; False если это не человек (организация, город, предмет, абстракция)"
    )
    role_and_ties: str = Field(
        default="",
        description="Кто этот человек: должность, компания, статус, связь с автором и другими людьми (одной фразой со строчной буквы)",
    )
    key_facts: list[str] = Field(
        default_factory=list,
        description="2-6 ключевых обобщенных фактов: ИНН/ЕГРЮЛ, компании, судебные дела, компетенции, договоренности, контакты (со строчной буквы, без дублей)",
    )
    current_status: str = Field(
        default="",
        description="Актуальный статус взаимодействия или дел на последнюю дату (со строчной буквы; пусто, если нет данных)",
    )
    dated_entries: list[PersonDateEntry] = Field(
        default_factory=list,
        description="Хронологические записи по датам (заполнять, если переданы сырые фрагменты дневников; не позже сегодняшней даты)",
    )


@dataclass
class ParsedPersonNote:
    frontmatter: str
    bio_lines: list[str] = field(default_factory=list)
    dated_entries: list[tuple[date, str]] = field(default_factory=list)
    tail_lines: list[str] = field(default_factory=list)
    raw_text: str = ""


def parse_person_note(raw_text: str, date_fmt: str = "%d.%m.%Y") -> ParsedPersonNote:
    fm, body = split_frontmatter(raw_text)
    # Вырезаем предыдущий автогенерируемый блок "### Краткое досье" для идемпотентного пересбора
    dsec = find_outside_fences(body, DOSSIER_HEADING_RE)
    if dsec:
        h_start, h_end, m = dsec
        s_end = find_section_end(body, h_end, len(m.group("hashes")))
        body = (body[:h_start].rstrip() + "\n\n" + body[s_end:].lstrip()).strip()

    lines = body.splitlines()
    bio_lines: list[str] = []
    dated_entries: list[tuple[date, str]] = []
    tail_lines: list[str] = []

    in_fence = False
    in_tree_or_dates = False
    in_tail = False
    cur_year: int | None = None

    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            in_tail = True
            tail_lines.append(line)
            idx += 1
            continue
        if in_fence:
            tail_lines.append(line)
            idx += 1
            continue

        stripped = line.strip()
        if not stripped:
            if in_tail:
                tail_lines.append("")
            elif not in_tree_or_dates and bio_lines:
                bio_lines.append("")
            idx += 1
            continue

        ym = YEAR_LINE_RE.match(line)
        if not in_tail and ym:
            in_tree_or_dates = True
            cur_year = int(ym.group(1))
            idx += 1
            continue

        mm = MONTH_LINE_RE.match(line)
        if not in_tail and cur_year is not None and mm and norm_key(mm.group(1)) in MONTH_NAME_TO_NUM:
            in_tree_or_dates = True
            idx += 1
            continue

        tm = TREE_DATE_RE.match(line)
        if tm and not line.lstrip().startswith("|"):
            d_raw = tm.group(1) or tm.group(2)
            dt = parse_note_date(d_raw, date_fmt)
            if dt is not None:
                in_tree_or_dates = True
                parts = [tm.group(3).strip()] if tm.group(3).strip() else []
                scan = idx + 1
                while scan < len(lines):
                    nxt = lines[scan]
                    if not nxt.strip() or nxt.lstrip().startswith(FENCE):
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
                in_tree_or_dates = True
                parts = [fm_d.group(3).strip()] if fm_d.group(3).strip() else []
                scan = idx + 1
                while scan < len(lines):
                    nxt = lines[scan]
                    if not nxt.strip() or nxt.lstrip().startswith(FENCE):
                        break
                    if FLAT_DATE_RE.match(nxt) or TREE_DATE_RE.match(nxt) or HEADING_RE.match(nxt) or YEAR_LINE_RE.match(nxt):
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

        if not in_tree_or_dates and not in_tail:
            bio_lines.append(line.rstrip())
        else:
            in_tail = True
            tail_lines.append(line)
        idx += 1

    while bio_lines and not bio_lines[0].strip():
        bio_lines.pop(0)
    while bio_lines and not bio_lines[-1].strip():
        bio_lines.pop()
    while tail_lines and not tail_lines[0].strip():
        tail_lines.pop(0)
    while tail_lines and not tail_lines[-1].strip():
        tail_lines.pop()

    return ParsedPersonNote(
        frontmatter=fm,
        bio_lines=bio_lines,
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


def merge_person_entries(
    existing: list[tuple[date, str]],
    incoming: list[tuple[date, str]],
    cutoff: date,
) -> dict[date, list[str]]:
    merged: dict[date, list[str]] = defaultdict(list)
    for dt, txt in existing:
        if dt > cutoff:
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
        if dt > cutoff:
            continue
        clean = txt.strip()
        if not clean:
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
            for dt, txt in sorted(grouped[year][month], key=lambda pair: pair[0], reverse=True):
                out.append(f"\t\t[[{dt.strftime(date_fmt)}]] {txt}")
    return "\n".join(out)


def render_dossier_block(
    role: str,
    key_facts: list[str],
    current_status: str,
    vindex: FullVaultIndex,
    proper_nouns: set[str] | None,
    linker: EntityLinker | None = None,
) -> str:
    def pol(s: str) -> str:
        c = clean_typography(s).lstrip("-•*– ").strip()
        linked = linker.link_text(c) if linker is not None else c
        return lowercase_leading_word(enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns), extra_proper=proper_nouns)

    lines: list[str] = []
    if role and role.strip():
        lines.append(f"– роль и связи: {pol(role)}")
    clean_facts: list[str] = []
    seen_f: set[str] = set()
    for f in key_facts or []:
        pf = pol(f)
        dk = norm_dedup_key(pf)
        if pf and dk and dk not in seen_f:
            seen_f.add(dk)
            clean_facts.append(pf)
    if clean_facts:
        lines.append("– ключевые факты:")
        for cf in clean_facts[:6]:
            lines.append(f"  – {cf}")
    if current_status and current_status.strip():
        lines.append(f"– текущий статус: {pol(current_status)}")
    if not lines:
        return ""
    return "### Краткое досье\n" + "\n".join(lines)


def render_person_note(
    parsed: ParsedPersonNote,
    dossier_md: str,
    merged_by_date: dict[date, list[str]],
    date_fmt: str = "%d.%m.%Y",
) -> str:
    sections: list[str] = []
    if parsed.bio_lines:
        sections.append("\n".join(parsed.bio_lines).strip())
    if dossier_md.strip():
        sections.append(dossier_md.strip())
    tree_md = render_tree_block(merged_by_date, date_fmt=date_fmt)
    if tree_md:
        sections.append(tree_md)
    if parsed.tail_lines:
        sections.append("\n".join(parsed.tail_lines).strip())
    body = "\n\n".join(s for s in sections if s and s.strip()).rstrip() + "\n"
    return (parsed.frontmatter + body) if parsed.frontmatter else body


def discover_person_notes(
    cfg: Config,
    vindex: FullVaultIndex,
    prompts: PromptBundle | None = None,
) -> list[Path]:
    explicit_names: set[str] = set()
    if prompts:
        for pn in prompts.proper_nouns:
            nk = norm_key(pn)
            if nk and nk not in NON_PERSON_STEMS:
                explicit_names.add(nk)
        for rule in prompts.disambiguation_rules:
            if "|" in rule:
                lbl = rule.split("|", 1)[0].strip().strip("[]").split("/")[-1].strip()
                nk = norm_key(lbl)
                if nk and nk not in NON_PERSON_STEMS and not nk.startswith("дело "):
                    explicit_names.add(nk)

    found: list[Path] = []
    seen_res: set[Path] = set()

    for _, md in vindex.regular_notes:
        if md.resolve() in seen_res:
            continue
        stem = md.stem.strip()
        nk = norm_key(stem)
        if not stem or len(stem) > 48 or nk in NON_PERSON_STEMS or nk in vindex.blacklist:
            continue
        if PASSWORD_FILE_RE.search(stem) or SKIP_SYSTEM_STEM_RE.search(stem):
            continue
        rel_parts = [p.lower() for p in md.relative_to(cfg.vault_root).parts[:-1]]
        if any(p in SKIP_DIR_PARTS for p in rel_parts):
            continue
        if _is_url_bookmark_note(md):
            continue

        in_person_dir = any(p in PERSON_DIR_NAMES for p in rel_parts)
        is_explicit = nk in explicit_names
        is_surname_shape = bool(SURNAME_EXT_RE.match(stem))
        is_fullname_shape = bool(FULL_NAME_RE.match(stem))

        if in_person_dir or is_explicit:
            seen_res.add(md.resolve())
            found.append(md)
            continue

        if is_surname_shape or is_fullname_shape:
            # Доп. проверка: если в корне/обычной папке, не пропускаем случайные нарицательные названия
            try:
                raw_head = md.read_text(encoding="utf-8-sig", errors="ignore")[:1500]
            except OSError:
                continue
            has_tag = bool(re.search(r"(?:tags?:|–|-)\s*(?:person|contact|связи|люди|персонаж)\b", raw_head, flags=re.IGNORECASE))
            if has_tag or PERSON_BODY_CUE_RE.search(raw_head) or is_surname_shape or is_fullname_shape:
                seen_res.add(md.resolve())
                found.append(md)

    return found


def collect_all_person_mentions(
    cfg: Config,
    vindex: FullVaultIndex,
    person_notes: list[Path],
    cutoff: date,
) -> tuple[dict[str, dict[date, list[str]]], dict[str, list[tuple[str, str]]], int]:
    """Один проход по всем дневникам (<= cutoff) и регулярным заметкам: собирает все упоминания по каждому персонажу."""
    person_norms = {norm_key(p.stem) for p in person_notes}
    alias_to_person: dict[str, str] = {}
    surname_base_to_person: dict[str, str] = {}
    ambiguous_bases: set[str] = set()

    for p in person_notes:
        pn = norm_key(p.stem)
        alias_to_person[pn] = pn
        for al in vindex.aliases_by_stem.get(p.stem, ()):
            alias_to_person[norm_key(al)] = pn
        if " " not in p.stem and SURNAME_EXT_RE.match(p.stem):
            sb = _surname_base(p.stem)
            if sb and len(sb) >= 4:
                if sb in surname_base_to_person and surname_base_to_person[sb] != pn:
                    ambiguous_bases.add(sb)
                else:
                    surname_base_to_person[sb] = pn
    for ab in ambiguous_bases:
        surname_base_to_person.pop(ab, None)

    cap_word_re = re.compile(r"\b([А-ЯЁ][а-яё]{3,})\b")
    daily_mentions: dict[str, dict[date, list[str]]] = defaultdict(lambda: defaultdict(list))
    ref_mentions: dict[str, list[tuple[str, str]]] = defaultdict(list)
    skipped_future = 0

    def extract_matching_persons(unit_text: str) -> set[str]:
        if PEOPLE_KAIZEN_RE.search(unit_text or ''):
            return set()
        matched: set[str] = set()
        for m in WIKILINK_RE.finditer(unit_text):
            tgt = norm_key(m.group(1).split("/")[-1])
            if tgt in alias_to_person:
                matched.add(alias_to_person[tgt])
            else:
                # Проверяем, если ссылка вида [[Останину Владимиру Валерьевичу]] содержит фамилию персонажа
                first_tok = tgt.split()[0] if tgt else ""
                if first_tok:
                    sb = _surname_base(first_tok)
                    if sb in surname_base_to_person:
                        matched.add(surname_base_to_person[sb])
        for wm in cap_word_re.finditer(unit_text):
            sb = _surname_base(wm.group(1))
            if sb in surname_base_to_person:
                matched.add(surname_base_to_person[sb])
        return matched

    # 1. Все дневники строго <= cutoff
    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > cutoff:
            skipped_future += 1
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
                skip_sec = any(k in h_low for k in SKIP_DAILY_SECTIONS) or any(k in h_low for k in PEOPLE_SKIP_EXTRA_SECS)
                idx += 1
                continue
            if skip_sec or not ln.strip() or PLAN_TASK_LINE_RE.match(ln) or PEOPLE_KAIZEN_RE.search(ln):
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
            unit_text = " ".join(block).strip()
            if unit_text:
                for pn in extract_matching_persons(unit_text):
                    bucket = daily_mentions[pn][day]
                    dk = norm_dedup_key(unit_text)
                    if dk and not any(norm_dedup_key(prev) == dk for prev in bucket):
                        bucket.append(unit_text)
            idx = scan

    # 2. Обратные ссылки из недневниковых заметок Vault (кроме самой заметки и реестра контроля)
    person_paths_res = {p.resolve() for p in person_notes}
    for _, md in vindex.regular_notes:
        if md.resolve() in person_paths_res:
            continue
        if norm_key(md.stem) in ("контроль и отложенные задачи", "системные инструкции lego"):
            continue
        try:
            raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = redact_passwords_only(body)
        in_fence = False
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence or "[[" not in ln:
                continue
            s = ln.strip()
            if len(s) < 10:
                continue
            for m in WIKILINK_RE.finditer(s):
                tgt = norm_key(m.group(1).split("/")[-1])
                if tgt in alias_to_person:
                    pn = alias_to_person[tgt]
                    if len(ref_mentions[pn]) < 15:
                        ref_mentions[pn].append((md.stem, s[:300]))

    return daily_mentions, ref_mentions, skipped_future


def _load_people_cache(reset_cache: bool, cutoff: date, date_fmt: str) -> dict:
    empty = {"schema_version": 1, "people": {}}
    if reset_cache or not PEOPLE_STATE_PATH.exists():
        return empty
    try:
        raw = PEOPLE_STATE_PATH.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return empty
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("people"), dict):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        backup_file(PEOPLE_STATE_PATH, tag="people_state_corrupt")
    return empty


def _save_people_cache(cache: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(PEOPLE_STATE_PATH, json.dumps(cache, ensure_ascii=False, indent=2) + "\n")


def _polish_fact(text: str, vindex: FullVaultIndex, linker: EntityLinker | None, proper_nouns: set[str] | None, date_str: str) -> str:
    cleaned = clean_typography(text)
    cleaned = re.sub(rf"^(?:\[\[{re.escape(date_str)}\]\]|{re.escape(date_str)})\s*[-–:]?\s*", "", cleaned).strip()
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)


def _validate_person_stop_loss(
    parsed: ParsedPersonNote,
    new_text: str,
    merged_by_date: dict[date, list[str]],
    cutoff: date,
) -> list[str]:
    errors: list[str] = []
    future = sorted(dt for dt in merged_by_date.keys() if dt > cutoff)
    if future:
        errors.append(f"обнаружены даты из будущего ({len(future)})")
    orig_dates = {dt for dt, _ in parsed.dated_entries if dt <= cutoff}
    missing = sorted(orig_dates - set(merged_by_date.keys()))
    if missing:
        errors.append(f"потеряны исходные даты ({len(missing)})")
    for bio_ln in parsed.bio_lines:
        if bio_ln.strip() and norm_dedup_key(bio_ln) not in norm_dedup_key(new_text):
            errors.append(f"потеряна исходная строка биографии: {bio_ln[:60]}")
    return errors


def _synthesize_one_person(
    gemini,
    cfg: Config,
    vindex: FullVaultIndex,
    person_name: str,
    parsed: ParsedPersonNote,
    day_map: dict[date, list[str]],
    refs: list[tuple[str, str]],
    cutoff: date,
    vault_catalog: str,
) -> dict:
    cutoff_str = cutoff.strftime(cfg.date_format)
    bio_ctx = "\n".join(parsed.bio_lines).strip() or "(карточка пока пуста)"
    ref_ctx = "\n".join(f"- Из [[{st}]]: {sn}" for st, sn in refs[:12]) if refs else "(нет)"

    # Формируем хронологические пакеты (защита от переполнения контекста для очень частых персонажей)
    all_days = sorted(d for d in day_map.keys() if d <= cutoff)
    batches: list[tuple[list[date], str]] = []
    cur_d: list[date] = []
    cur_c: list[str] = []
    cur_l = 0
    for d in all_days:
        d_str = d.strftime(cfg.date_format)
        blk = f"=== {d_str} ===\n" + "\n".join(f"- {u}" for u in day_map[d])
        if cur_c and (cur_l + len(blk) > MAX_BATCH_CHARS or len(cur_d) >= MAX_BATCH_DATES):
            batches.append((cur_d, "\n\n".join(cur_c)))
            cur_d, cur_c, cur_l = [], [], 0
        cur_d.append(d)
        cur_c.append(blk)
        cur_l += len(blk)
    if cur_c:
        batches.append((cur_d, "\n\n".join(cur_c)))

    if len(batches) <= 1:
        sys_prompt = f"""
Ты - системный аналитик и архивариус личной базы знаний Obsidian.
Задача: проверить, является ли сущность «{person_name}» конкретным человеком, обобщить все факты о нем в краткое досье и разложить хронологию по датам (строго не позже {cutoff_str}).

{vault_catalog}

Строгие правила JSON PersonDossierOutput:
1. Если «{person_name}» - НЕ конкретный человек (а город, предмет, компания, абстракция или документ), верни is_person=False и пустые списки.
2. Извлекай ТОЛЬКО факты, непосредственно относящиеся к «{person_name}» (игнорируй чужие события на той же дате).
3. Сохраняй ВСЕ важные детали: ФИО, должности, компании, ИНН/ОГРН/ЕГРЮЛ, номера судебных дел, суммы, поручения, договоренности, оценки и контекст встреч.
4. Даты строго дд.мм.гггг из исходного материала и строго не позже {cutoff_str}. Не выдумывай фактов.
5. Без длинных тире (только " - "), без двойных двоеточий, после двоеточия со строчной буквы (кроме имен собственных и аббревиатур).
""".strip()
        day_blob = batches[0][1] if batches else "(упоминаний в дневниках нет)"
        user_msg = (
            f"Персонаж: {person_name}\n\n"
            f"Текущее содержимое карточки:\n{bio_ctx}\n\n"
            f"Упоминания в других заметках:\n{ref_ctx}\n\n"
            f"Упоминания в ежедневных записях (до {cutoff_str}):\n{day_blob}"
        )
        out = call_gemini_structured(gemini, cfg, sys_prompt, [user_msg], PersonDossierOutput)
        return out.model_dump()

    # Многопакетный режим для персонажей с большой историей
    batch_sys = f"""
Ты - точный архивариус базы знаний Obsidian. Извлеки из пакета дневников ВСЕ факты, относящиеся к человеку «{person_name}» (даты строго дд.мм.гггг и не позже {cutoff_str}).
Если «{person_name}» не является человеком, верни is_person=False. Сохраняй все цифры, ФИО, компании, суммы и договоренности. Без длинных тире и двойных двоеточий.
""".strip()
    collected_recs: list[dict] = []
    is_person_votes = 0
    for b_dates, b_text in batches:
        d_from, d_to = b_dates[0].strftime(cfg.date_format), b_dates[-1].strftime(cfg.date_format)
        b_out = call_gemini_structured(
            gemini,
            cfg,
            batch_sys,
            [f"Персонаж: {person_name}\nКарточка: {bio_ctx}\nПериод: {d_from} - {d_to}\n\n{b_text}"],
            PersonBatchExtraction,
        )
        if b_out.is_person:
            is_person_votes += 1
            for r in b_out.dated_entries:
                collected_recs.append(r.model_dump())

    if is_person_votes == 0:
        return {"is_person": False, "role_and_ties": "", "key_facts": [], "current_status": "", "dated_entries": []}

    # Финальный синтез краткого досье по собранной хронологии
    summary_sys = (
        f"Сформируй лаконичное обобщенное досье по человеку «{person_name}» (role_and_ties, key_facts, current_status) "
        "на основе его хронологии и ссылок. Поле dated_entries оставь пустым. Без длинных тире и двойных двоеточий."
    )
    timeline_str = "\n".join(f"- {r['date_str']}: {r['text']}" for r in collected_recs)[-24000:]
    dos_out = call_gemini_structured(
        gemini,
        cfg,
        summary_sys,
        [f"Персонаж: {person_name}\nКарточка: {bio_ctx}\nСсылки:\n{ref_ctx}\n\nХронология:\n{timeline_str}"],
        PersonDossierOutput,
    )
    res = dos_out.model_dump()
    res["is_person"] = True
    res["dated_entries"] = collected_recs
    return res


def run_people_audit(
    cfg: Config,
    vindex: FullVaultIndex,
    prompts: PromptBundle | None = None,
    apply: bool = False,
    person_filter: str = "",
    reset_cache: bool = False,
    until: date | None = None,
) -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    PEOPLE_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    today = date.today()
    cutoff = min(until, today) if until is not None else today
    cutoff_str = cutoff.strftime(cfg.date_format)

    proper_nouns = prompts.proper_nouns if prompts else None
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None

    all_person_notes = discover_person_notes(cfg, vindex, prompts)
    filter_tokens = [norm_key(x) for x in person_filter.split(",") if x.strip()] if person_filter else []
    if filter_tokens:
        # Также позволяем явно указать любую существующую заметку через --person
        chosen: list[Path] = []
        seen_c: set[Path] = set()
        for tok in filter_tokens:
            direct = vindex.find_note(tok)
            if direct and direct.exists() and direct.resolve() not in seen_c:
                seen_c.add(direct.resolve())
                chosen.append(direct)
        for p in all_person_notes:
            if p.resolve() not in seen_c and any(tok in norm_key(p.stem) for tok in filter_tokens):
                seen_c.add(p.resolve())
                chosen.append(p)
        person_notes = chosen
    else:
        person_notes = all_person_notes

    daily_mentions, ref_mentions, skipped_future = collect_all_person_mentions(cfg, vindex, person_notes, cutoff=cutoff)

    # Отбираем только персонажей, у которых есть хотя бы 1 упоминание в источниках Obsidian
    active_notes: list[tuple[Path, int]] = []
    for p in person_notes:
        pn = norm_key(p.stem)
        cnt = sum(len(v) for v in daily_mentions.get(pn, {}).values()) + len(ref_mentions.get(pn, []))
        if cnt > 0:
            active_notes.append((p, cnt))

    # Приоритет: Денисов и Останин первыми, далее по убыванию числа упоминаний
    def _rank_person(item: tuple[Path, int]) -> tuple[int, int, str]:
        nk = norm_key(item[0].stem)
        prio = 0 if nk in ("денисов", "останин") else 1
        return (prio, -item[1], nk)

    active_notes.sort(key=_rank_person)
    print(
        f"[PEOPLE_AUDIT] Отсечка: <= {cutoff_str} (будущих дневников проигнорировано: {skipped_future}) | "
        f"кандидатов: {len(person_notes)} | с упоминаниями: {len(active_notes)}",
        flush=True,
    )

    cache = _load_people_cache(reset_cache=reset_cache, cutoff=cutoff, date_fmt=cfg.date_format)
    vault_catalog = vindex.format_catalog_section(limit=1200)
    gemini = create_gemini_client(cfg)

    report_lines: list[str] = [
        "---",
        "type: people-audit-report",
        f"date: {datetime.now().strftime('%d.%m.%Y')}",
        f"time: {datetime.now().strftime('%H:%M:%S')}",
        "---",
        "",
        f"# Отчет аудита персонажей Obsidian ({datetime.now().strftime('%d.%m.%Y %H:%M:%S')})",
        f"– режим: {'ПРИМЕНЕНИЕ (--apply)' if apply else 'ПРЕДПРОСМОТР (--dry-run)'}",
        f"– верхняя граница дат: <= {cutoff_str} (будущих дневников проигнорировано: {skipped_future})",
        f"– персонажей с упоминаниями: {len(active_notes)}",
        "",
        "## Итоги по карточкам персонажей",
    ]

    updated_cnt = 0
    skipped_non_person = 0
    had_errors = False

    for idx, (p_path, m_cnt) in enumerate(active_notes, start=1):
        stem = p_path.stem
        pn = norm_key(stem)
        raw = p_path.read_text(encoding="utf-8-sig", errors="ignore")
        parsed = parse_person_note(raw, cfg.date_format)
        day_map = daily_mentions.get(pn, {})
        refs = ref_mentions.get(pn, [])

        sig_payload = json.dumps(
            {
                "cutoff": cutoff_str,
                "bio": parsed.bio_lines,
                "days": {d.isoformat(): day_map[d] for d in sorted(day_map.keys())},
                "refs": refs,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        p_hash = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:16]
        cached = cache["people"].get(pn)

        if isinstance(cached, dict) and cached.get("hash") == p_hash:
            result_data = cached["data"]
            print(f"  [{idx}/{len(active_notes)}] {stem} (упоминаний: {m_cnt}) [кэш]", flush=True)
        else:
            print(f"  [{idx}/{len(active_notes)}] {stem} (упоминаний: {m_cnt}) -> анализ Gemini...", flush=True)
            try:
                result_data = _synthesize_one_person(
                    gemini, cfg, vindex, stem, parsed, day_map, refs, cutoff=cutoff, vault_catalog=vault_catalog
                )
            except FatalGeminiError:
                raise
            except Exception as exc:
                had_errors = True
                log.error("[PEOPLE_AUDIT] Ошибка по %s: %s", stem, exc)
                print(f"    [ОШИБКА] {stem}: {exc} (прогресс предыдущих персонажей сохранен)", flush=True)
                break
            cache["people"][pn] = {"hash": p_hash, "data": result_data}
            _save_people_cache(cache)

        if not result_data.get("is_person"):
            skipped_non_person += 1
            report_lines.append(f"– {p_path.name}: пропущен (ИИ классифицировал как не-персонаж)")
            print(f"    -> пропущен (не персонаж)", flush=True)
            continue

        incoming: list[tuple[date, str]] = []
        for r in result_data.get("dated_entries") or []:
            d_raw = str((r or {}).get("date_str") or "").strip()
            txt = str((r or {}).get("text") or "").strip()
            if not d_raw or not txt:
                continue
            dt_val = parse_note_date(d_raw, cfg.date_format)
            if dt_val is None or dt_val > cutoff:
                continue
            pol = _polish_fact(txt, vindex, linker, proper_nouns, d_raw)
            if pol:
                incoming.append((dt_val, pol))

        merged = merge_person_entries(parsed.dated_entries, incoming, cutoff=cutoff)
        dossier_md = render_dossier_block(
            str(result_data.get("role_and_ties") or ""),
            list(result_data.get("key_facts") or []),
            str(result_data.get("current_status") or ""),
            vindex,
            proper_nouns,
            linker=linker,
        )
        candidate = render_person_note(parsed, dossier_md, merged, date_fmt=cfg.date_format)
        sl_errs = _validate_person_stop_loss(parsed, candidate, merged, cutoff=cutoff)
        new_cnt = sum(len(v) for v in merged.values())

        if sl_errs:
            had_errors = True
            atomic_write_text(PEOPLE_PREVIEW_DIR / p_path.name, candidate)
            st_lbl = f"STOP-LOSS ({'; '.join(sl_errs)})"
            log.error("[PEOPLE_AUDIT] %s -> %s", p_path.name, st_lbl)
        elif apply:
            if candidate == raw:
                st_lbl = f"уже актуален (записей: {new_cnt})"
            else:
                bkp = backup_file(p_path, tag="people_audit_orig")
                atomic_write_text(p_path, candidate)
                updated_cnt += 1
                st_lbl = f"обновлен (записей: {len(parsed.dated_entries)} -> {new_cnt}, бэкап: {bkp.name if bkp else 'нет'})"
        else:
            atomic_write_text(PEOPLE_PREVIEW_DIR / p_path.name, candidate)
            st_lbl = f"предпросмотр (записей: {len(parsed.dated_entries)} -> {new_cnt})"

        report_lines.append(f"– {p_path.name}: {st_lbl}")
        print(f"    -> {st_lbl}", flush=True)

    backup_file(PEOPLE_REPORT_PATH, tag="people_audit_report")
    atomic_write_text(PEOPLE_REPORT_PATH, "\n".join(report_lines).rstrip() + "\n")
    print(
        f"[PEOPLE_AUDIT] Завершено: обновлено карточек {updated_cnt} | пропущено не-персонажей {skipped_non_person} | отчет: {PEOPLE_REPORT_PATH}",
        flush=True,
    )
    return {
        "had_errors": had_errors,
        "updated_count": updated_cnt,
        "skipped_non_person": skipped_non_person,
        "total_active": len(active_notes),
        "report_path": str(PEOPLE_REPORT_PATH),
    }

# V83_CONSOLIDATED_ATOMIC_WRITE_PEOPLE
_BASE_ATOMIC_WRITE_PEOPLE = atomic_write_text


def atomic_write_text(path, content, *args, **kwargs):
    if isinstance(content, str):
        _tp = Path(path)
        if _tp.suffix.lower() == ".md":
            try:
                from bricks.date_line_merger import consolidate_same_date_lines
                content, _ = consolidate_same_date_lines(content, stem=_tp.stem)
            except Exception:
                pass
            try:
                import json as _j56
                from bricks.vault_link_canon import VaultCanonicalLinker
                _cp = Path(__file__).resolve().parent.parent / "handoff" / "vault_link_canon.json"
                if _cp.exists():
                    _lk = VaultCanonicalLinker(_j56.loads(_cp.read_text(encoding="utf-8-sig")))
                    content, _, _ = _lk.link_markdown_document(content, current_stem=_tp.stem)
            except Exception:
                pass
    return _BASE_ATOMIC_WRITE_PEOPLE(path, content, *args, **kwargs)

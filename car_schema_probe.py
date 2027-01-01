from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from bricks.prompt_loader import load_prompt_bundle
from lego_core import (
    FENCE,
    PASSWORD_FILE_RE,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    SingleInstanceLock,
    atomic_write_text,
    backup_file,
    load_config,
    norm_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = SCRIPT_DIR / "handoff"
LOCK_PATH = HANDOFF_DIR / ".car_schema_probe.lock"
STATE_PATH = HANDOFF_DIR / "car_probe_state.json"
REPORT_PATH = HANDOFF_DIR / "car_probe_report.md"

PRIMARY_STEMS = (
    "Требуется сделать в машине",
    "обслуживание машины",
    "машин",
)

TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
GROUP_RE = re.compile(
    r"^(?:\*\*)?(?:ГРУППА\s+[А-ЯA-Z0-9]|По состоянию на\s+\[\[?\d{2}\.\d{2}\.\d{4})",
    flags=re.IGNORECASE,
)
CAR_NOTE_NAME_RE = re.compile(
    r"машин|авто|запчаст|шистов|аккор|аккумулятор|бензонасос|грм|коробк\w*\s+передач|ламп|тормоз|масл",
    flags=re.IGNORECASE,
)
CAR_DAILY_RE = re.compile(
    r"\b(?:машин\w*|автомобил\w*|аккор\w*|шистов\w*|тормоз\w*|глушител\w*|бампер\w*|"
    r"антифриз\w*|двигател\w*|мотор\w*|грм|бензонасос\w*|аккумулятор\w*|подвеск\w*|"
    r"ходовой|ходовая|коробк\w*\s+передач|акпп|мкпп|замен\w*\s+масл\w*|масл\w*\s+(?:в\s+двиг|мотор|аккор|доли)|"
    r"фильтр\w*\s+(?:маслян|воздушн|салонн|топливн)|пробег\w*|шиномонтаж\w*|"
    r"колес\w*|резин\w*|сход[- ]?развал|колодк\w*|суппорт\w*|стойк\w*|амортизатор\w*|"
    r"свеч\w*\s+зажиган|подушк\w*\s+двиг|печк\w*|фары|линз\w*|автосервис\w*|"
    r"техосмотр\w*|осаго|каско|автомойк\w*|заправк\w*)\b",
    flags=re.IGNORECASE,
)
CAR_LINK_RE = re.compile(
    r"\[\[(?:[^\]|]*/)?(?:машин|Требуется сделать в машине|обслуживание машины)(?:\|[^\]]*)?\]\]",
    flags=re.IGNORECASE,
)


def make_fence(text: str) -> str:
    tick = chr(96)
    runs = re.findall(re.escape(tick) + r"+", text)
    max_run = max((len(r) for r in runs), default=0)
    return tick * max(3, max_run + 1)


def load_probe_state(state_path: Path) -> dict:
    default_state = {
        "schema_version": 1,
        "last_run_date": "",
        "last_run_time": "",
        "runs_count": 0,
        "car_notes_count": 0,
        "daily_hits_count": 0,
    }
    if not state_path.exists():
        return default_state
    try:
        raw = state_path.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return default_state
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return default_state
        merged = dict(default_state)
        merged.update(parsed)
        return merged
    except (OSError, json.JSONDecodeError, ValueError):
        backup_file(state_path, tag="car_probe_corrupt")
        return default_state


def read_safe_body(md_path: Path) -> str:
    raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
    _, body = split_frontmatter(raw)
    return redact_passwords_only(body)


def discover_car_notes(cfg: Config, vindex: FullVaultIndex) -> tuple[list[Path], list[Path]]:
    primary: list[Path] = []
    seen_res: set[Path] = set()
    daily_dir_res = cfg.daily_dir.resolve()

    def add_primary(p: Path | None) -> None:
        if p and p.exists() and p.is_file():
            rp = p.resolve()
            if rp not in seen_res and not PASSWORD_FILE_RE.search(p.stem):
                seen_res.add(rp)
                primary.append(p)

    for stem in PRIMARY_STEMS:
        add_primary(vindex.find_note(stem))
    add_primary(cfg.vault_root / "Обучение" / "На обработку" / "Требуется сделать в машине.md")
    add_primary(cfg.vault_root / "Обучение" / "На обработку" / "обслуживание машины.md")

    secondary: list[Path] = []

    def add_secondary(p: Path | None) -> None:
        if p and p.exists() and p.is_file():
            rp = p.resolve()
            if rp not in seen_res and not PASSWORD_FILE_RE.search(p.stem) and norm_key(p.stem) not in vindex.blacklist:
                seen_res.add(rp)
                secondary.append(p)

    for p in primary:
        body = read_safe_body(p)
        in_fence = False
        for line in body.splitlines():
            if line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in WIKILINK_RE.finditer(line):
                target = m.group(1).split("/")[-1].strip()
                if target and not PASSWORD_FILE_RE.search(target):
                    tp = vindex.find_note(target)
                    if tp and tp.parent.resolve() != daily_dir_res and parse_note_date(tp.stem, cfg.date_format) is None:
                        add_secondary(tp)

    primary_norms = {norm_key(p.stem) for p in primary}
    for _, md in vindex.regular_notes:
        if md.resolve() in seen_res or PASSWORD_FILE_RE.search(md.stem):
            continue
        if norm_key(md.stem) in vindex.blacklist:
            continue
        if CAR_NOTE_NAME_RE.search(md.stem):
            add_secondary(md)
            continue
        try:
            body = read_safe_body(md)
        except OSError:
            continue
        for m in WIKILINK_RE.finditer(body):
            t_norm = norm_key(m.group(1).split("/")[-1])
            if t_norm in primary_norms:
                add_secondary(md)
                break

    secondary.sort(key=lambda p: str(p.relative_to(cfg.vault_root)).lower())
    return primary, secondary


def extract_structure(body: str) -> dict:
    lines = body.splitlines()
    headings: list[str] = []
    groups: list[str] = []
    tables: list[dict] = []

    in_fence = False
    idx = 0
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
            headings.append(f"L{idx + 1}: {line.strip()}")
            idx += 1
            continue

        if GROUP_RE.match(line.strip()):
            groups.append(f"L{idx + 1}: {line.strip()}")

        if "|" in line and (idx + 1) < len(lines) and TABLE_SEP_RE.match(lines[idx + 1]):
            header = line.strip()
            separator = lines[idx + 1].strip()
            start_ln = idx + 1
            data_rows: list[str] = []
            scan = idx + 2
            while scan < len(lines):
                cur = lines[scan]
                if not cur.strip() or cur.lstrip().startswith(FENCE) or HEADING_RE.match(cur) or "|" not in cur:
                    break
                data_rows.append(cur.strip())
                scan += 1
            tables.append(
                {
                    "start_line": start_ln,
                    "end_line": scan,
                    "header": header,
                    "separator": separator,
                    "rows_count": len(data_rows),
                    "first_rows": data_rows[:3],
                    "last_rows": data_rows[-2:] if len(data_rows) > 3 else [],
                }
            )
            idx = scan
            continue

        idx += 1

    return {"line_count": len(lines), "headings": headings, "groups": groups, "tables": tables}


def scan_daily_car_mentions(vindex: FullVaultIndex, date_fmt: str) -> dict:
    matched_days: list[dict] = []
    by_month: Counter[str] = Counter()
    total_lines = 0
    total_chars = 0

    for day, md_path in sorted(vindex.dated_notes.items()):
        if not md_path.exists():
            continue
        try:
            body = read_safe_body(md_path)
        except OSError:
            continue
        in_fence = False
        hits: list[str] = []
        for raw_line in body.splitlines():
            if raw_line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            s = raw_line.strip()
            if not s:
                continue
            if CAR_DAILY_RE.search(s) or CAR_LINK_RE.search(s):
                hits.append(s)

        if hits:
            day_str = day.strftime(date_fmt)
            m_key = f"{day.month:02d}.{day.year}"
            by_month[m_key] += 1
            joined_len = sum(len(h) + 1 for h in hits)
            total_lines += len(hits)
            total_chars += joined_len
            matched_days.append(
                {
                    "date": day_str,
                    "lines_count": len(hits),
                    "chars": joined_len,
                    "sample": hits[0][:140],
                }
            )

    est_tokens = math.ceil(total_chars / 2.2) if total_chars else 0
    return {
        "total_daily_notes": len(vindex.dated_notes),
        "matched_days_count": len(matched_days),
        "first_date": matched_days[0]["date"] if matched_days else "нет",
        "last_date": matched_days[-1]["date"] if matched_days else "нет",
        "total_lines": total_lines,
        "total_chars": total_chars,
        "est_tokens": est_tokens,
        "by_month": dict(by_month),
        "matched_days": matched_days,
    }


def main() -> int:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    now = datetime.now()
    today_str = now.strftime("%d.%m.%Y")
    time_str = now.strftime("%H:%M:%S")

    with SingleInstanceLock(LOCK_PATH):
        state = load_probe_state(STATE_PATH)
        vindex = FullVaultIndex.build(cfg)
        prompts = load_prompt_bundle(cfg, vindex)
        if prompts.link_blacklist:
            vindex.apply_blacklist(prompts.link_blacklist)

        primary_notes, secondary_notes = discover_car_notes(cfg, vindex)
        daily_stats = scan_daily_car_mentions(vindex, cfg.date_format)

        out: list[str] = [
            "---",
            "type: car-schema-probe",
            f"date: {today_str}",
            f"time: {time_str}",
            "---",
            "",
            f"# Диагностика автомобильных заметок и дневников ({today_str} {time_str})",
            "",
            "## Сводка по ежедневным заметкам",
            f"– всего дневников в индексе: {daily_stats['total_daily_notes']}",
            f"– дневников с упоминаниями машины: {daily_stats['matched_days_count']}",
            f"– диапазон дат: {daily_stats['first_date']} -> {daily_stats['last_date']}",
            f"– найдено строк: {daily_stats['total_lines']} (символов: {daily_stats['total_chars']}, оценка токенов: {daily_stats['est_tokens']})",
            "– распределение по месяцам (мм.гггг -> число дневников):",
        ]
        for mk, cnt in daily_stats["by_month"].items():
            out.append(f"  – {mk}: {cnt}")

        out.append("")
        out.append("## Ключевые заметки по машине (полный дамп структуры и содержимого)")
        tables_found_console: list[str] = []
        for p in primary_notes:
            rel = str(p.relative_to(cfg.vault_root)).replace("\\", "/")
            body = read_safe_body(p)
            st = extract_structure(body)
            out.append(f"### Файл: {rel}")
            out.append(f"– размер байт: {p.stat().st_size} | строк: {st['line_count']} | таблиц: {len(st['tables'])}")
            if st["headings"]:
                out.append("– заголовки:")
                for h in st["headings"]:
                    out.append(f"  – {h}")
            if st["groups"]:
                out.append("– группы и срезы:")
                for g in st["groups"]:
                    out.append(f"  – {g}")
            if st["tables"]:
                out.append("– обнаруженные таблицы:")
                for ti, tbl in enumerate(st["tables"], start=1):
                    out.append(f"  – таблица {ti} (строки {tbl['start_line']}-{tbl['end_line']}, строк данных: {tbl['rows_count']}):")
                    out.append(f"    – заголовок: {tbl['header']}")
                    out.append(f"    – разделитель: {tbl['separator']}")
                    tables_found_console.append(f"{rel} [таблица {ti}, строк {tbl['rows_count']}]: {tbl['header']}")
            snippet = body[:20000].rstrip()
            fence = make_fence(snippet)
            out.append(f"{fence}markdown")
            out.append(snippet)
            out.append(fence)
            out.append("")

        out.append("## Связанные и дочерние заметки по машине")
        if not secondary_notes:
            out.append("– связанные заметки не обнаружены")
        for p in secondary_notes:
            rel = str(p.relative_to(cfg.vault_root)).replace("\\", "/")
            body = read_safe_body(p)
            st = extract_structure(body)
            out.append(f"– файл: {rel} (байт: {p.stat().st_size}, строк: {st['line_count']}, таблиц: {len(st['tables'])})")
            for ti, tbl in enumerate(st["tables"], start=1):
                out.append(f"  – таблица {ti} (строки {tbl['start_line']}-{tbl['end_line']}, строк данных: {tbl['rows_count']}): {tbl['header']}")
                tables_found_console.append(f"{rel} [таблица {ti}, строк {tbl['rows_count']}]: {tbl['header']}")
                for r in tbl["first_rows"]:
                    out.append(f"    – пример: {r[:160]}")

        out.append("")
        out.append("## Список дневников с упоминаниями машины (последние 40)")
        for item in daily_stats["matched_days"][-40:]:
            out.append(f"– {item['date']} (строк: {item['lines_count']}): {item['sample']}")

        report_text = "\n".join(out).rstrip() + "\n"
        backup_file(REPORT_PATH, tag="car_probe")
        atomic_write_text(REPORT_PATH, report_text)

        state["last_run_date"] = today_str
        state["last_run_time"] = time_str
        state["runs_count"] = int(state.get("runs_count", 0)) + 1
        state["car_notes_count"] = len(primary_notes) + len(secondary_notes)
        state["daily_hits_count"] = daily_stats["matched_days_count"]
        backup_file(STATE_PATH, tag="car_probe_state")
        atomic_write_text(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

        print(f"[OK] Отчет сформирован: {REPORT_PATH}")
        print(f"– ключевых заметок по машине: {len(primary_notes)}")
        print(f"– связанных заметок по машине: {len(secondary_notes)}")
        print(f"– найдено таблиц по машине: {len(tables_found_console)}")
        for tline in tables_found_console:
            print(f"  – {tline}")
        print(f"– дневников с упоминаниями машины: {daily_stats['matched_days_count']} из {daily_stats['total_daily_notes']}")
        print(f"– диапазон дневников: {daily_stats['first_date']} -> {daily_stats['last_date']}")
        print(f"– оценка токенов корпуса дневников: {daily_stats['est_tokens']}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
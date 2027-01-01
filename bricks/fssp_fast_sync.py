# FSSP_CLICKABLE_DATES_V1
from __future__ import annotations

import inspect
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import bricks.fssp_audit as fssp_audit
from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import load_prompt_bundle
from lego_core import (
    FENCE,
    MONTHS_RU,
    FullVaultIndex,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    load_config,
    log,
    norm_dedup_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

LOCK_PATH = BASE_DIR / "handoff" / ".fssp_fast_sync.lock"
LEDGER_PATH = BASE_DIR / "handoff" / "fssp_ledger.json"
REPORT_PATH = BASE_DIR / "handoff" / "fssp_audit_report.md"

SYNC_START = "<!-- FSSP_SYNC_START -->"
SYNC_END = "<!-- FSSP_SYNC_END -->"
ARCHIVE_CUTOFF = date(2025, 9, 22)

# Без ошибочного \b после ]] - надежно ловит [[22.09.2025]], [[Дневник/22.09.2025|22.09.2025]] и 22.09.2025
DATE_LINE_START_RE = re.compile(
    r"^\s*(?:[-*–]\s*)?(?:\[\[(?:[^\]|]*/)?(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]+)?\]\]|(\d{2}\.\d{2}\.\d{4})(?!\d))"
)
HUB_LINK_LINE_RE = re.compile(r"^\s*\[\[([^\]|]+)(?:\|[^\]]+)?\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
DATE_ONLY_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
OPEN_TASK_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)\s+\[\s\]\s+")
IP_NUM_RE = re.compile(r"(?:№\s*)?\d{3,8}[/-]\d{2}[/-]\d{4,6}[-–](?:ИП|СД)\b", flags=re.IGNORECASE)
FSSP_FACT_RE = re.compile(
    r"\b(?:фссп|гуфссп|пристав\w*|исполнительн\w*\s+производств\w*|исполнительн\w*\s+лист\w*|"
    r"грузд\w*|арест\w*\s+(?:счет|карт|имуществ|средств)|прожиточн\w*\s+минимум\w*|"
    r"пко\s+скм|пко\s+асв|коллектор\w*|удержан\w*\s+по\s+ип)\b",
    flags=re.IGNORECASE,
)
SKIP_SECTIONS = (
    "приоритетные задачи",
    "задачи и планы",
    "корректировка плана",
    "невыполненн",
    "контроль",
    "отложенные задачи",
    "уведомления обработки",
    "сводка изменений",
    "исчерпывающий ответ",
)


class _FileLock:
    def __init__(self, lock_path: Path, wait_sec: float = 15.0):
        self.lock_path = lock_path
        self.wait_sec = wait_sec
        self._fd: int | None = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + self.wait_sec
            while True:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        os.close(self._fd)
                        self._fd = None
                        raise RuntimeError(f"Процесс уже запущен ({self.lock_path.name})") from exc
                    time.sleep(0.5)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            if os.name == "nt":
                import msvcrt
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(self._fd)
            self._fd = None


def _fmt_rub(val) -> str:
    try:
        num = float(val or 0)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    if abs(num - round(num)) < 0.005:
        return f"{round(num):,}".replace(",", " ") + " руб."
    return f"{num:,.2f}".replace(",", " ").replace(".", ",") + " руб."


def _call_dynamic(fn, pool: dict):
    sig = inspect.signature(fn)
    kwargs = {}
    for pname, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if pname in pool:
            kwargs[pname] = pool[pname]
            continue
        pl = pname.lower()
        if "vindex" in pl and "vindex" in pool:
            kwargs[pname] = pool["vindex"]
        elif "cfg" in pl and "cfg" in pool:
            kwargs[pname] = pool["cfg"]
        elif "excerpt" in pl and "excerpts" in pool:
            kwargs[pname] = pool["excerpts"]
        elif ("event" in pl or "item" in pl) and "events" in pool:
            kwargs[pname] = pool["events"]
        elif "cutoff" in pl or "ref_date" in pl or "until" in pl:
            kwargs[pname] = pool["today"]
        elif "since" in pl:
            kwargs[pname] = None
        elif "fmt" in pl and "date_fmt" in pool:
            kwargs[pname] = pool["date_fmt"]
    return fn(**kwargs)


def _refresh_or_load_cases(cfg, vindex: FullVaultIndex) -> list[dict]:
    today = date.today()
    today_str = today.strftime(cfg.date_format)
    cases_list: list[dict] = []

    try:
        pool = {"cfg": cfg, "vindex": vindex, "today": today, "date_fmt": cfg.date_format}
        ex_res = _call_dynamic(fssp_audit.collect_fssp_excerpts, pool)
        excerpts = ex_res[0] if isinstance(ex_res, tuple) else ex_res
        pool["excerpts"] = excerpts
        offline_events = _call_dynamic(fssp_audit.extract_fssp_events_offline, pool)
        pool["events"] = offline_events
        cons_res = _call_dynamic(fssp_audit.consolidate_fssp_cases, pool)
        raw_cases = cons_res[0] if isinstance(cons_res, tuple) else (cons_res.get("cases") if isinstance(cons_res, dict) and "cases" in cons_res else cons_res)
        cases_list = list(raw_cases.values()) if isinstance(raw_cases, dict) else list(raw_cases or [])
        if cases_list:
            LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                LEDGER_PATH,
                json.dumps({"updated": today_str, "mode": "offline_deterministic", "cases": cases_list}, ensure_ascii=False, indent=2) + "\n",
            )
            print(f"[FSSP_FAST] Локальный реестр fssp_ledger.json пересчитан: дел ИП -> {len(cases_list)}", flush=True)
    except Exception as exc:
        log.warning("[FSSP_FAST] Пересчет fssp_audit офлайн пропущен (%s), читаю локальный реестр.", exc)

    if not cases_list and LEDGER_PATH.exists():
        try:
            data = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases_list = list(data.get("cases") or [])
        except (OSError, json.JSONDecodeError, ValueError):
            cases_list = []

    return [c for c in cases_list if isinstance(c, dict)]


def _collect_daily_fssp_chronology(vindex: FullVaultIndex, since: date, until: date) -> dict[date, list[str]]:
    by_day: dict[date, list[str]] = defaultdict(list)
    seen_per_day: dict[date, set[str]] = defaultdict(set)

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day <= since or day > until or not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = redact_passwords_only(body)
        in_fence = False
        skip_sec = False

        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                h_low = hm.group(2).lower()
                skip_sec = any(k in h_low for k in SKIP_SECTIONS)
                continue
            if skip_sec or not ln.strip() or OPEN_TASK_RE.match(ln):
                continue
            s = re.sub(r"^\s*(?:[-*–•]|\d+\.)\s+(?:\[[xX/\-]\]\s+)?", "", ln).strip()
            if not s or len(s) < 12:
                continue
            if IP_NUM_RE.search(s) or FSSP_FACT_RE.search(s):
                dk = norm_dedup_key(s)
                if dk and dk not in seen_per_day[day]:
                    seen_per_day[day].add(dk)
                    by_day[day].append(s)

    return by_day


def _extract_case_last_date(c: dict, date_fmt: str) -> date:
    cand_dates: list[date] = []
    for k in ("last_date", "updated_date", "event_date", "date_str", "open_date"):
        val = str(c.get(k) or "").strip()
        if val:
            d = parse_note_date(val, date_fmt)
            if d:
                cand_dates.append(d)
    for ev in (c.get("events") or []):
        if isinstance(ev, dict):
            for k in ("date_str", "date"):
                d = parse_note_date(str(ev.get(k) or "").strip(), date_fmt)
                if d:
                    cand_dates.append(d)
    return max(cand_dates) if cand_dates else date.min


def _polish_line(text: str, vindex: FullVaultIndex, linker: EntityLinker | None, proper_nouns: set[str] | None) -> str:
    cleaned = clean_typography(text).strip()
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    linked = auto_link_dates(vindex.reconcile_wikilinks(linked))
    linked = re.sub(r"\[\[ФССП(?:\|([^\]]+))?\]\]", lambda m: m.group(1) or "ФССП", linked)
    return enforce_lowercase_after_colon(linked, extra_proper=proper_nouns)


def _build_fssp_sync_block(
    cfg,
    vindex: FullVaultIndex,
    cases: list[dict],
    by_day: dict[date, list[str]],
    linker: EntityLinker | None,
    proper_nouns: set[str] | None,
) -> str:
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    today = date.today()
    lines: list[str] = [
        SYNC_START,
        f"## 📊 Актуальный реестр ИП и события ФССП (обновлено {now_str})",
        f"– консолидировано исполнительных производств в реестре: {len(cases)}",
    ]

    if cases:
        lines.extend(["", "### Реестр исполнительных производств (по дате последнего события)"])
        sorted_cases = sorted(cases, key=lambda c: (_extract_case_last_date(c, cfg.date_format), float(c.get("amount_rub") or 0)), reverse=True)
        for c in sorted_cases:
            ip_num = str(c.get("ip_number") or c.get("case_label") or "без номера").strip()
            cred = str(c.get("creditor") or "").strip()
            amt = _fmt_rub(c.get("amount_rub"))
            status = str(c.get("status") or "статус не уточнен").strip()
            banks = ", ".join(str(b) for b in (c.get("banks") or []) if b)
            last_dt = _extract_case_last_date(c, cfg.date_format)
            last_dt_s = f"[[{last_dt.strftime(cfg.date_format)}]]" if last_dt != date.min else "дата не указана"

            for ev in (c.get("events") or []):
                if not isinstance(ev, dict):
                    continue
                ev_dt = parse_note_date(str(ev.get("date_str") or ev.get("date") or "").strip(), cfg.date_format)
                ev_txt = str(ev.get("text") or ev.get("summary") or ev.get("description") or "").strip()
                if ev_dt and ARCHIVE_CUTOFF < ev_dt <= today and ev_txt:
                    cand = f"{ip_num}: {ev_txt}" if ip_num and ip_num not in ev_txt else ev_txt
                    dk = norm_dedup_key(cand)
                    if dk and not any(norm_dedup_key(x) == dk for x in by_day[ev_dt]):
                        by_day[ev_dt].append(cand)

            row_parts = [f"{ip_num}", f"последнее событие: {last_dt_s}", f"статус: {status}"]
            if amt:
                row_parts.append(f"сумма: {amt}")
            if cred and cred.lower() != "не указан":
                row_parts.append(f"взыскатель: {cred}")
            if banks:
                row_parts.append(f"банки: {banks}")
            lines.append("– " + _polish_line(" | ".join(row_parts), vindex, linker, proper_nouns))

    lines.insert(3, f"– дат с событиями после [[{ARCHIVE_CUTOFF.strftime(cfg.date_format)}]]: {len(by_day)}")
    lines.extend(["", "### Хронология событий ФССП и ИП (с 23.09.2025 по актуальную дату)"])
    if by_day:
        grouped: dict[int, dict[int, list[tuple[date, str]]]] = defaultdict(lambda: defaultdict(list))
        for dt, items in by_day.items():
            for txt in items:
                grouped[dt.year][dt.month].append((dt, txt))

        for year in sorted(grouped.keys(), reverse=True):
            lines.append(str(year))
            for month in sorted(grouped[year].keys(), reverse=True):
                lines.append(f"\t{MONTHS_RU.get(month, '').capitalize()}")
                month_items = sorted(grouped[year][month], key=lambda pair: pair[0], reverse=True)
                for dt, txt in month_items:
                    pol = _polish_line(txt, vindex, linker, proper_nouns)
                    d_str = dt.strftime(cfg.date_format)
                    pol = re.sub(rf"^(?:\[\[{re.escape(d_str)}\]\]|{re.escape(d_str)})\s*[-–:]?\s*", "", pol).strip()
                    lines.append(f"\t\t[[{d_str}]] {pol}")
    else:
        lines.append("– новых записей по ФССП в дневниках после 22.09.2025 не найдено")

    lines.append(SYNC_END)
    return "\n".join(lines) + "\n"


def _is_top_hub_line(ln: str) -> bool:
    m = HUB_LINK_LINE_RE.match(ln)
    if not m:
        return False
    inner = m.group(1).split("/")[-1].strip()
    return not bool(DATE_ONLY_RE.match(inner))


def _place_block_at_top_of_fssp_note(fssp_path: Path, block_md: str) -> bool:
    raw = fssp_path.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)

    # 1. Полностью вырезаем старый блок, где бы он ни находился (в том числе из хвоста файла)
    clean_body = re.sub(
        rf"\n*{re.escape(SYNC_START)}[\s\S]*?{re.escape(SYNC_END)}\n*",
        "\n\n",
        body,
    ).strip("\r\n")

    # 2. Находим позицию строго перед первой датой (например [[22.09.2025]]) или после верхних ссылок
    lines = clean_body.splitlines()
    ins_idx = None
    for idx, ln in enumerate(lines):
        if DATE_LINE_START_RE.match(ln) or HEADING_RE.match(ln) or re.match(r"^20\d{2}\s*$", ln):
            ins_idx = idx
            break

    if ins_idx is None:
        ins_idx = 0
        while ins_idx < len(lines) and (not lines[ins_idx].strip() or _is_top_hub_line(lines[ins_idx])):
            ins_idx += 1

    head_part = "\n".join(lines[:ins_idx]).strip()
    tail_part = "\n".join(lines[ins_idx:]).strip()
    parts = [p for p in (head_part, block_md.strip(), tail_part) if p]
    new_body = "\n\n".join(parts).rstrip() + "\n"
    new_raw = (fm + new_body) if fm else new_body

    if new_raw == raw:
        return False
    backup_file(fssp_path, tag="fssp_top")
    atomic_write_text(fssp_path, new_raw)
    return True


def sync_fssp_direct() -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        prompts = load_prompt_bundle(cfg, vindex)
        if prompts.link_blacklist:
            vindex.apply_blacklist(prompts.link_blacklist)
        linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None

        fssp_path = vindex.find_note("ФССП")
        if not fssp_path or not fssp_path.exists():
            candidate = cfg.vault_root / "Право" / "ФССП.md"
            fssp_path = candidate if candidate.exists() else None
        if not fssp_path:
            raise FileNotFoundError("Заметка Право / ФССП.md не найдена в Vault")

        cases = _refresh_or_load_cases(cfg, vindex)
        by_day = _collect_daily_fssp_chronology(vindex, since=ARCHIVE_CUTOFF, until=date.today())
        block_md = _build_fssp_sync_block(cfg, vindex, cases, by_day, linker, prompts.proper_nouns)
        changed = _place_block_at_top_of_fssp_note(fssp_path, block_md)

        now_s = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        rep = "\n".join(
            [
                f"# Отчет прямой синхронизации ФССП ({now_s})",
                f"– целевой файл: {fssp_path}",
                f"– дел ИП в реестре: {len(cases)}",
                f"– дат с событиями после [[{ARCHIVE_CUTOFF.strftime(cfg.date_format)}]]: {len(by_day)}",
                f"– блок размещен в верхней части ФССП.md: {'да' if changed else 'уже актуален'}",
            ]
        ) + "\n"
        atomic_write_text(REPORT_PATH, rep)
        print(rep, flush=True)

        written_lines = fssp_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        print("=== КОНТРОЛЬ ПЕРВЫХ 30 СТРОК ФАЙЛА Право/ФССП.md ===", flush=True)
        for i, ln in enumerate(written_lines[:30], start=1):
            print(f"{i:2d} | {ln}", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sync_fssp_direct()


if __name__ == "__main__":
    main()
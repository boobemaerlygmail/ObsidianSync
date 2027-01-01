from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.car_audit import (
    _polish_new_record,
    _validate_stop_loss,
    merge_entries_by_date,
    parse_car_note,
    render_car_note,
)
from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import load_prompt_bundle
from lego_core import (
    FENCE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    log,
    norm_dedup_key,
    redact_passwords_only,
    split_frontmatter,
)

LOCK_PATH = BASE_DIR / "handoff" / ".car_repair_sync.lock"
REPORT_PATH = BASE_DIR / "handoff" / "car_repair_sync_report.md"

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
OPEN_TASK_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)\s+\[\s\]\s+")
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

# Жесткий фильтр бытовых совпадений (дерево, продукты, дом, инструмент)
NON_CAR_NOISE_RE = re.compile(
    r"\b(?:rubio\s+monocoat|сливочн\w*\s+масл|растительн\w*\s+масл|подсолнечн\w*\s+масл|оливков\w*\s+масл|"
    r"шуруповерт\w*|торцы|сруб\w*|доск\w*|шкант\w*|саморез\w*|посуд\w*|крышу\s+навеса|ложусь\s+спать)\b",
    flags=re.IGNORECASE,
)

CAR_SERVICE_RE = re.compile(
    r"\b(?:шистов\w*|автосервис\w*|правый\s+поворот|спектр\w*|автоград\w*|станислав\s+автосервис|"
    r"провернуло\s+клапан|клапан\w*|гбц|диагностик\w*|автомастер\w*|перечень\s+деталей|запчаст\w*)\b",
    flags=re.IGNORECASE,
)

CAR_MAIN_RE = re.compile(
    r"\b(?:машин\w*|автомобил\w*|аккор\w*|грм|клапан\w*|гбц|помп\w*|навесн\w*\s+рем\w*|приводн\w*\s+рем\w*|"
    r"свеч\w*\s+зажиган|замен\w*\s+свеч|замен\w*\s+масл\w*|маслян\w*\s+фильтр|воздушн\w*\s+фильтр|"
    r"салонн\w*\s+фильтр|топливн\w*\s+фильтр|тормозн\w*|суппорт\w*|колодк\w*|антифриз\w*|охлаждающ\w*\s+жидкост|"
    r"шистов\w*|автосервис\w*|правый\s+поворот|спектр\w*|автоград\w*|пробег\w*|подвеск\w*|ходов\w*|"
    r"бампер\w*|глушител\w*|бензонасос\w*|аккумулятор\w*|аренд\w*\s+машин|запчаст\w*|перечень\s+деталей)\b",
    flags=re.IGNORECASE,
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


def collect_car_repair_facts(vindex: FullVaultIndex, since_year: int = 2025) -> tuple[list[tuple[date, str]], list[tuple[date, str]]]:
    today = date.today()
    mashin_facts: list[tuple[date, str]] = []
    service_facts: list[tuple[date, str]] = []

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > today or day.year < since_year or not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = redact_passwords_only(body)
        in_fence = False
        skip_sec = False
        seen_day: set[str] = set()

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
            if not s or len(s) < 15:
                continue
            if NON_CAR_NOISE_RE.search(s):
                continue

            is_service = bool(CAR_SERVICE_RE.search(s))
            is_main = is_service or bool(CAR_MAIN_RE.search(s))
            if not is_main:
                continue

            dk = norm_dedup_key(s)
            if not dk or dk in seen_day:
                continue
            seen_day.add(dk)

            mashin_facts.append((day, s))
            if is_service:
                service_facts.append((day, s))

    return mashin_facts, service_facts


def sync_car_repairs(apply: bool = False) -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        prompts = load_prompt_bundle(cfg, vindex)
        if prompts.link_blacklist:
            vindex.apply_blacklist(prompts.link_blacklist)
        linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None
        today = date.today()

        raw_mashin, raw_service = collect_car_repair_facts(vindex, since_year=2025)

        pol_mashin = [
            (dt, _polish_new_record(txt, vindex, linker, prompts.proper_nouns, dt.strftime(cfg.date_format)))
            for dt, txt in raw_mashin
        ]
        pol_service = [
            (dt, _polish_new_record(txt, vindex, linker, prompts.proper_nouns, dt.strftime(cfg.date_format)))
            for dt, txt in raw_service
        ]

        targets = [
            ("машин", pol_mashin),
            ("Автосервис", pol_service),
        ]

        report_lines = [
            f"# Отчет синхронизации ремонтов автомобиля ({datetime.now().strftime('%d.%m.%Y %H:%M:%S')})",
            f"– режим: {'ПРИМЕНЕНИЕ (--apply)' if apply else 'ПРОВЕРКА'}",
            f"– найдено фактов в дневниках (2025-2026): для машин.md -> {len(pol_mashin)}, для Автосервис.md -> {len(pol_service)}",
            "",
        ]

        for stem, incoming in targets:
            tpath = vindex.find_note(stem)
            if not tpath or not tpath.exists():
                report_lines.append(f"– {stem}.md: файл не найден")
                continue

            raw_note = tpath.read_text(encoding="utf-8-sig", errors="ignore")
            parsed = parse_car_note(raw_note, cfg.date_format)
            merged = merge_entries_by_date(parsed.dated_entries, incoming, cutoff=today)
            candidate_text = render_car_note(parsed, merged, date_fmt=cfg.date_format)
            sl_errors = _validate_stop_loss(tpath.name, parsed, candidate_text, merged, cutoff=today)

            orig_cnt = len(parsed.dated_entries)
            new_cnt = sum(len(v) for v in merged.values())
            if sl_errors:
                status = "STOP-LOSS (запись отменена): " + "; ".join(sl_errors)
            elif apply and candidate_text != raw_note:
                bkp = backup_file(tpath, tag="car_repair_sync")
                atomic_write_text(tpath, candidate_text)
                status = f"обновлен (бэкап: {bkp.name if bkp else 'нет'})"
            else:
                status = "без изменений" if candidate_text == raw_note else "готово к записи (проверка)"

            report_lines.append(f"– {tpath.name}: записей {orig_cnt} -> {new_cnt} | {status}")

        # Отдельный вывод всех записей по ремонту клапанов/ГРМ/свечей за 30.08.2026 - 30.09.2026
        aug_sep = [(dt, txt) for dt, txt in pol_mashin if date(2026, 8, 30) <= dt <= date(2026, 9, 30)]
        report_lines.extend(["", "## Записи по ремонту автомобиля за 30.08.2026 - 30.09.2026"])
        if aug_sep:
            for dt, txt in sorted(aug_sep, key=lambda x: x[0]):
                report_lines.append(f"– {dt.strftime(cfg.date_format)}: {txt[:180]}")
        else:
            report_lines.append("– записей за указанный период не найдено")

        rep_md = "\n".join(report_lines).rstrip() + "\n"
        atomic_write_text(REPORT_PATH, rep_md)
        print(rep_md, flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Детерминированная синхронизация ремонтов авто в машин.md и Автосервис.md")
    parser.add_argument("--apply", action="store_true", help="Записать изменения в заметки Vault")
    args = parser.parse_args()
    sync_car_repairs(apply=args.apply)


if __name__ == "__main__":
    main()
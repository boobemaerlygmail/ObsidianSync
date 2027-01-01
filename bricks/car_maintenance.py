# CAR_MAINT_AUTO_LINK_V2
# CAR_MAINT_CLICKABLE_DATES_V1
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    ensure_clickable_dates_in_md,
    FENCE,
    WIKILINK_RE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    log,
    norm_dedup_key,
    parse_note_date,
    split_frontmatter,
)

SCHEDULE_PATH = BASE_DIR / "config" / "car_schedule.json"
OVERRIDES_PATH = BASE_DIR / "config" / "car_verified_overrides.json"
REPORT_PATH = BASE_DIR / "handoff" / "car_maintenance_report.md"
LOCK_PATH = BASE_DIR / "handoff" / ".car_maintenance.lock"

MAINT_START = "<!-- CAR_MAINTENANCE_START -->"
MAINT_END = "<!-- CAR_MAINTENANCE_END -->"
PLAN_START = "<!-- CAR_PLAN_START -->"
PLAN_END = "<!-- CAR_PLAN_END -->"
ARCHIVE_HEADING = "## 🗂️ Архив записей"

MILEAGE_TAGGED_RE = re.compile(
    r"(?:пробег\w*[^\d\n]{0,12}(\d{2,3}[\s.,]?\d{3}|\d{2,3})\s*(тыс\.?\s*км|км)?(?!\s*(?:руб|р\.|₽))|"
    r"(\d{2,3}[\s.,]?\d{3}|\d{2,3})\s*(тыс\.?\s*км|км)\b)",
    flags=re.IGNORECASE,
)
DATE_ANY_RE = re.compile(r"(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|\b(\d{2}\.\d{2}\.\d{4})\b)")
HUB_LINE_RE = re.compile(r"^\s*\[\[[^\]]+\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
TREE_ITEM_RE = re.compile(r"^\t{2,}(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.+)$")
CHECKBOX_DONE_RE = re.compile(r"^\s*[-*]\s+\[[xX]\]\s+(.+)$")
CHECKBOX_OPEN_RE = re.compile(r"^\s*[-*]\s+\[\s\]\s+(.+)$")
TASK_LINE_SKIP_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s+\[\s\]\s+")
CAR_HINT_RE = re.compile(
    r"\b(?:машин\w*|авто\w*|шистов\w*|сервис\w*|масл\w*|фильтр\w*|свеч\w*|грм|помп\w*|ремен\w*|ремн\w*|клапан\w*|тормоз\w*|антифриз\w*|пробег\w*)\b",
    flags=re.IGNORECASE,
)
DONE_FACT_RE = re.compile(
    r"\b(?:выкуплен\w*|выкупил\w*|купил\w*|забрал\w*|поменял\w*|заменил\w*|установил\w*|установлен\w*|"
    r"отремонтировал\w*|отремонтирован\w*|сделал\w*|сделан\w*|прикрутил\w*|зафиксировал\w*|промыл\w*|помыл\w*)\b",
    flags=re.IGNORECASE,
)
ACTION_NEED_RE = re.compile(
    r"\b(?:требуется|нужно|надо|необходимо|проверить|показать|прикрутить|зафиксировать|осмотр\w*|"
    r"подозрен\w*|недостатк\w*|дефект\w*|оторван\w*|слетает|звук|шум|течь|стук|вибрац\w*|"
    r"замен\w*|купить|выкупить|забрать|поехать|заехать|диагностик\w*|ремонт\w*)\b",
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


def _fmt_km(val: int) -> str:
    return f"{val:,}".replace(",", " ")


def _parse_km(num_raw: str, unit_raw: str) -> int | None:
    digits = re.sub(r"[^\d]", "", num_raw or "")
    if not digits:
        return None
    val = int(digits)
    if unit_raw and "тыс" in unit_raw.lower() and val < 2000:
        val *= 1000
    if 10_000 <= val <= 1_500_000:
        return val
    return None


def _extract_km_from_line(ln: str) -> int | None:
    kms = []
    for mm in MILEAGE_TAGGED_RE.finditer(ln):
        n_raw = mm.group(1) or mm.group(3) or ""
        u_raw = mm.group(2) or mm.group(4) or ""
        km_val = _parse_km(n_raw, u_raw)
        if km_val is not None:
            kms.append(km_val)
    return max(kms) if kms else None


def _extract_car_records_and_mileage(cfg, vindex: FullVaultIndex) -> tuple[list[tuple[str, date | None, int | None, str]], dict[date, int]]:
    stems = ("машин", "Автосервис", "обслуживание машины", "Бенз", "Игорь Шистов")
    records: list[tuple[str, date | None, int | None, str]] = []
    mileage_by_date: dict[date, int] = {}
    today = date.today()

    def register_km(dt: date | None, km: int | None) -> None:
        if dt and km and dt <= today:
            if dt not in mileage_by_date or km > mileage_by_date[dt]:
                mileage_by_date[dt] = km

    for stem in stems:
        p = vindex.find_note(stem)
        if not p or not p.exists():
            continue
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        _, body = split_frontmatter(raw)
        in_fence = False
        active_dt: date | None = None
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence or not ln.strip():
                continue
            dm = DATE_ANY_RE.search(ln)
            if dm:
                parsed_dt = parse_note_date(dm.group(1) or dm.group(2), "%d.%m.%Y")
                active_dt = parsed_dt if (parsed_dt and parsed_dt <= today) else None
            elif not ln.startswith(("\t", "  ")):
                active_dt = None
            dt = active_dt
            if dt and dt > today:
                continue
            km = _extract_km_from_line(ln)
            register_km(dt, km)
            records.append((p.stem, dt, km, ln.strip()))

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > today or day.year < 2025 or not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        in_fence = False
        skip_sec = False
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^#{1,6}\s+", ln):
                hl = ln.lower()
                skip_sec = any(k in hl for k in ("приоритетные задачи", "задачи и планы", "невыполненн", "контроль", "отложенные", "сводка изменений"))
                continue
            if skip_sec or not ln.strip() or TASK_LINE_SKIP_RE.match(ln):
                continue
            if not CAR_HINT_RE.search(ln):
                continue
            km = _extract_km_from_line(ln)
            register_km(day, km)
            records.append((md_path.stem, day, km, ln.strip()))

    return records, mileage_by_date


def _compute_current_km(records: list[tuple[str, date | None, int | None, str]], mileage_by_date: dict[date, int]) -> int:
    core_stems = {"машин", "Бенз", "обслуживание машины", "Автосервис"}
    dated_core = [(dt, km) for src, dt, km, _ in records if src in core_stems and dt and km]
    if not dated_core:
        return max(mileage_by_date.values()) if mileage_by_date else 0

    dated_core.sort(key=lambda x: (x[0], x[1]), reverse=True)
    recent_vals = [km for _, km in dated_core[:7]]
    med = statistics.median(recent_vals)
    valid = [km for _, km in dated_core[:7] if abs(km - med) <= 30_000]
    return max(valid) if valid else int(med)


def _resolve_mileage_for_date(dt: date | None, line_km: int | None, mileage_by_date: dict[date, int]) -> tuple[int, bool]:
    if line_km:
        return line_km, False
    if not dt or not mileage_by_date:
        return 0, False
    if dt in mileage_by_date:
        return mileage_by_date[dt], False
    best_km = 0
    best_diff = 999
    for d_k, km_v in mileage_by_date.items():
        diff = abs((d_k - dt).days)
        if diff <= 14 and diff < best_diff:
            best_diff = diff
            best_km = km_v
    return best_km, (best_km > 0)


def _extract_active_plan_items(raw_todo: str, max_items: int = 15) -> list[str]:
    done_keys: set[str] = set()
    manual_open: list[str] = []

    m_plan = re.search(rf"{re.escape(PLAN_START)}([\s\S]*?){re.escape(PLAN_END)}", raw_todo)
    if m_plan:
        for ln in m_plan.group(1).splitlines():
            dm = CHECKBOX_DONE_RE.match(ln)
            if dm:
                done_keys.add(norm_dedup_key(dm.group(1)))
                continue
            om = CHECKBOX_OPEN_RE.match(ln)
            if om:
                txt = om.group(1).strip()
                if txt and not (DONE_FACT_RE.search(txt) and not ACTION_NEED_RE.search(txt)):
                    manual_open.append(txt)

    today = date.today()
    candidates: list[tuple[date, str]] = []
    for ln in raw_todo.splitlines():
        tm = TREE_ITEM_RE.match(ln)
        if not tm:
            continue
        d_raw = tm.group(1) or tm.group(2)
        dt = parse_note_date(d_raw, "%d.%m.%Y")
        if not dt or dt > today or (today - dt).days > 45:
            continue
        txt = tm.group(3).strip()
        if not txt:
            continue
        if DONE_FACT_RE.search(txt) and not ACTION_NEED_RE.search(txt):
            continue
        if ACTION_NEED_RE.search(txt):
            candidates.append((dt, f"{txt} *(от [[{d_raw}]])*"))

    candidates.sort(key=lambda x: x[0], reverse=True)

    out: list[str] = []
    seen: set[str] = set(done_keys)
    for txt in manual_open:
        dk = norm_dedup_key(txt)
        if dk and dk not in seen:
            seen.add(dk)
            out.append(txt)
    for _, txt in candidates:
        dk = norm_dedup_key(re.sub(r"\s*\*\(от[^)]+\)\*", "", txt))
        if dk and dk not in seen:
            seen.add(dk)
            out.append(txt)
        if len(out) >= max_items:
            break
    return out


def _rebuild_todo_note(raw_t: str, maint_block: str, plan_block: str) -> str:
    fm, body = split_frontmatter(raw_t)
    clean = re.sub(rf"\n*{re.escape(MAINT_START)}[\s\S]*?{re.escape(MAINT_END)}\n*", "\n", body)
    clean = re.sub(rf"\n*{re.escape(PLAN_START)}[\s\S]*?{re.escape(PLAN_END)}\n*", "\n", clean)
    clean = re.sub(rf"\n*---\n*{re.escape(ARCHIVE_HEADING)}\n*", "\n", clean)
    clean = clean.strip()

    lines = clean.splitlines()
    hub_lines: list[str] = []
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or HUB_LINE_RE.match(lines[idx])):
        if lines[idx].strip():
            hub_lines.append(lines[idx].strip())
        idx += 1
    archive_body = "\n".join(lines[idx:]).strip()

    parts: list[str] = []
    if hub_lines:
        parts.append("\n".join(hub_lines))
    parts.append(maint_block.strip())
    parts.append(plan_block.strip())
    if archive_body:
        parts.append(f"---\n\n{ARCHIVE_HEADING}\n\n{archive_body}")

    new_body = "\n\n".join(parts).rstrip() + "\n"
    return (fm + new_body) if fm else new_body


def run_car_maintenance_analysis(apply: bool = False, cfg=None, vindex=None, verbose: bool = False) -> dict:
    with _FileLock(LOCK_PATH):
        cfg = cfg if cfg is not None else load_config()
        vindex = vindex if vindex is not None else FullVaultIndex.build(cfg)
        if not SCHEDULE_PATH.exists():
            return {"current_km": 0, "alerts": [], "markdown": "", "updated_note": False}

        sched = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8-sig"))
        warn_before = int(sched.get("warn_before_km", 1000))
        global_excludes = [e.lower() for e in (sched.get("global_exclude") or [])]
        items = list(sched.get("items") or [])

        ov_map: dict = {}
        if OVERRIDES_PATH.exists():
            try:
                ov_map = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8-sig")).get("overrides") or {}
            except (OSError, json.JSONDecodeError, ValueError):
                ov_map = {}

        records, mileage_by_date = _extract_car_records_and_mileage(cfg, vindex)
        current_km = _compute_current_km(records, mileage_by_date)

        now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
        results: list[dict] = []

        for item in items:
            kws = [k.lower() for k in item.get("keywords") or []]
            excludes = global_excludes + [e.lower() for e in item.get("exclude") or []]
            interval = int(item.get("interval_km") or 10000)

            # CAR_MAINT_ECHO_GUARD_V2: отсев эха автоотчетов, планов и интервалов вместо фактического пробега
            echo_skip_rx = re.compile(
                r"(?:просрочено\s+на|в\s+норме,\s*осталось|план\s+был\s+на|порог\s+предупреждения|актуальный\s+пробег|"
                r"последняя\s+замена\s*:|не\s+менял|не\s+выполн|требуется\s+замен|нужно\s+замен|рекоменд|интервал\s+\d|допуск\s+ford|"
                r"подтвержденн\w*\s+последн|car_maintenance|car_passport|контроль\s+ремонта|проверить\s+допуск)",
                re.I,
            )
            matched = []
            for src, dt, line_km, text in records:
                plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text).lower()
                if not any(kw in plain for kw in kws):
                    continue
                if any(ex in plain for ex in excludes) or echo_skip_rx.search(plain):
                    continue
                safe_line_km = line_km if not (dt and dt.year >= 2025 and line_km and line_km < 300000) else None
                eff_km, is_approx = _resolve_mileage_for_date(dt, safe_line_km, mileage_by_date)
                if dt and dt.year >= 2025 and eff_km and eff_km < 300000:
                    continue
                matched.append((dt or date.min, eff_km, is_approx, src, text))

            if matched:
                matched.sort(key=lambda x: (x[0], 1 if x[1] > 0 else 0, x[1]), reverse=True)
                last_dt, last_km, is_approx, last_src, last_text = matched[0]
            else:
                last_dt, last_km, is_approx, last_src, last_text = date.min, 0, False, "", ""

            ov = ov_map.get(item["id"])
            ov_approx_date = False
            if ov:
                ov_dt = parse_note_date(str(ov.get("date") or ""), "%d.%m.%Y")
                ov_km = int(ov.get("km") or 0)
                ver_dt = parse_note_date(str(ov.get("verified_as_of") or ""), "%d.%m.%Y")
                cutoff_dt = ver_dt if ver_dt else ov_dt
                if ov_dt and ov_km > 0 and (last_dt == date.min or (cutoff_dt and cutoff_dt >= last_dt) or (last_km > 0 and last_km < ov_km)):
                    last_dt, last_km = ov_dt, ov_km
                    ov_approx_date = bool(ov.get("approximate"))
                    is_approx = ov_approx_date
                    last_src = "реестр (ориентир)" if ov_approx_date else "подтверждено"
                    last_text = str(ov.get("note") or "")

            if current_km <= 0 or last_km <= 0:
                status = "УТОЧНИТЬ ПРОБЕГ" if last_dt != date.min else "НЕТ ДАННЫХ"
                left = 0
                next_km = 0
            else:
                next_km = last_km + interval
                left = next_km - current_km
                if left <= 0:
                    status = "КРИТИЧНО"
                elif left <= warn_before:
                    status = "СКОРО"
                else:
                    status = "НОРМА"

            date_label = (
                f"~{last_dt.strftime('%m.%Y')}"
                if (ov_approx_date and last_dt != date.min)
                else (last_dt.strftime("%d.%m.%Y") if last_dt != date.min else "не указана")
            )
            results.append(
                {
                    "id": item["id"],
                    "title": item["title"],
                    "interval_km": interval,
                    "last_km": last_km,
                    "is_approx": is_approx,
                    "last_date": date_label,
                    "last_src": last_src,
                    "last_text": last_text[:130],
                    "next_km": next_km,
                    "left_km": left,
                    "status": status,
                }
            )

        order = {"КРИТИЧНО": 0, "СКОРО": 1, "УТОЧНИТЬ ПРОБЕГ": 2, "НЕТ ДАННЫХ": 3, "НОРМА": 4}
        results.sort(key=lambda x: (order.get(x["status"], 9), x["left_km"]))

        lines = [
            MAINT_START,
            f"## 🚗 Регламент ТО по пробегу (обновлено [[{datetime.now().strftime('%d.%m.%Y')}]] {datetime.now().strftime('%H:%M')})",
            f"– актуальный пробег по базе: {_fmt_km(current_km)} км",
            f"– порог предупреждения: за {_fmt_km(warn_before)} км до регламента",
        ]
        alerts: list[str] = []

        for r in results:
            st = r["status"]
            km_pref = "~" if r["is_approx"] else ""
            if st == "КРИТИЧНО":
                ov_km = abs(r["left_km"])
                msg = f"🔴 {r['title']}: просрочено на {_fmt_km(ov_km)} км (последняя замена: {km_pref}{_fmt_km(r['last_km'])} км от [[{r['last_date']}]], план был на {_fmt_km(r['next_km'])} км)"
                lines.append(f"– {msg}")
                alerts.append(msg)
            elif st == "СКОРО":
                msg = f"🟡 {r['title']}: подготовиться, осталось {_fmt_km(r['left_km'])} км (до {_fmt_km(r['next_km'])} км; последняя замена: {km_pref}{_fmt_km(r['last_km'])} км от [[{r['last_date']}]])"
                lines.append(f"– {msg}")
                alerts.append(msg)
            elif st == "НОРМА":
                lines.append(
                    f"– 🟢 {r['title']}: в норме, осталось {_fmt_km(r['left_km'])} км (до {_fmt_km(r['next_km'])} км; последняя замена: {km_pref}{_fmt_km(r['last_km'])} км от [[{r['last_date']}]])"
                )
            elif st == "УТОЧНИТЬ ПРОБЕГ":
                lines.append(
                    f"– 🟠 {r['title']}: замена найдена ({r['last_date']}, источник [[{r['last_src']}]]), но пробег не зафиксирован - добавьте пробег в запись"
                )
            else:
                lines.append(
                    f"– ⚪ {r['title']}: нет данных о последней замене (интервал {_fmt_km(r['interval_km'])} км) - внесите факт замены в [[машин]] или [[Автосервис]]"
                )
        lines.append(MAINT_END)
        maint_block = "\n".join(lines) + "\n"

        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(REPORT_PATH, ensure_clickable_dates_in_md(maint_block))

        todo_path = vindex.find_note("Требуется сделать в машине")
        updated_note = False
        if apply and todo_path and todo_path.exists():
            raw_t = todo_path.read_text(encoding="utf-8-sig", errors="ignore")
            active_items = _extract_active_plan_items(raw_t)
            plan_lines = [
                PLAN_START,
                "## 🔧 Ближайшие работы и рекомендации (план)",
            ]
            if active_items:
                for it in active_items:
                    plan_lines.append(f"- [ ] {it}")
            else:
                plan_lines.append("– открытых внеплановых работ не обнаружено")
            plan_lines.append(PLAN_END)
            plan_block = "\n".join(plan_lines) + "\n"

            new_t = _rebuild_todo_note(raw_t, maint_block, plan_block)
            if new_t != raw_t:
                backup_file(todo_path, tag="car_maint")
                atomic_write_text(todo_path, ensure_clickable_dates_in_md(new_t))
                updated_note = True
                log.info("[CAR_MAINT] План работ и регламент ТО обновлены в %s", todo_path.name)

        if verbose:
            print("=== ДИАГНОСТИКА ИСТОЧНИКОВ ПО УЗЛАМ ===", flush=True)
            for r in results:
                print(
                    f"– {r['title']} | {r['status']} | дата={r['last_date']} | пробег={r['last_km']} | файл={r['last_src']} | строка={r['last_text']}",
                    flush=True,
                )

        return {
            "current_km": current_km,
            "alerts": alerts,
            "report_path": str(REPORT_PATH),
            "updated_note": updated_note,
            "markdown": maint_block,
        }


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Анализ регламента ТО и плана работ автомобиля")
    parser.add_argument("--apply", action="store_true", help="Обновить Требуется сделать в машине.md")
    parser.add_argument("--verbose", action="store_true", help="Показать найденные первоисточники по каждому узлу")
    args = parser.parse_args()
    res = run_car_maintenance_analysis(apply=args.apply, verbose=args.verbose)
    print(res["markdown"], flush=True)


if __name__ == "__main__":
    main()
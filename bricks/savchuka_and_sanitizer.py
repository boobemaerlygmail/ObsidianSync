from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import date
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    FENCE,
    MONTHS_RU,
    WIKILINK_RE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    log,
    parse_note_date,
    split_frontmatter,
)

LOCK_PATH = BASE_DIR / "handoff" / ".savchuka_sanitizer.lock"

# Управляющие и невидимые дефектные символы (эмодзи-связка сохранена)
UNREADABLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200c\u200e\u200f\u202a-\u202e\u2060\ufeff\ufffd]"
)

# Строгие детекторы обрывков кода (без ложного захвата HTML-якорей и валидных задач)
CODE_GARBAGE_PATTERNS = (
    re.compile(r"\bdataviewjs\b", flags=re.IGNORECASE),
    re.compile(r"tomorrow-nav-footer", flags=re.IGNORECASE),
    re.compile(r"^\s*//"),
    re.compile(r"\b(?:const|let|var)\s+[A-Za-z_]\w*\s*="),
    re.compile(r"\bdv\.(?:current|date|paragraph|span|el|pages|table|list)\s*\("),
    re.compile(r"\bp\.file\.name\b"),
    re.compile(r"\btypeof\s+[A-Za-z_][\w.]*"),
    re.compile(r"\bif\s*\([^)]*\)\s*\{"),
    re.compile(r"\belse\s*\{"),
    re.compile(r"\bfunction\s*\("),
    re.compile(r"\.(?:match|test|replace|split)\s*\(\s*/"),
    re.compile(r"(?:===|!==)"),
    re.compile(r"(?:&&|\|\|).*(?:[();{}\[\]]|typeof|dv\.|p\.)"),
    re.compile(r"^\s*[\{\}\[\];`]+\s*$"),
)

SAVCHUKA_ADDRESS = "Савчука, д. 8, кв. 46:"
TIME_RE = re.compile(r"\(?\b[0-2]?\d:[0-5]\d\b\)?")
DATE_TEXT_RE = re.compile(r"\b\d{2}\.\d{2}\.\d{4}\b")

# Строгие разделители (не перепрыгивают через запятую и точку с запятой)
ELEC_RE = re.compile(
    r"(?:электроэнерг\w*|электричеств\w*|электр\w*|свет\w*)(?:\s*[:=\-–]\s*|\s+)(\d{2,3}\s+\d{3}|\d{2,3}\.\d{3}|\d{4,7})(?:[.,]\d{1,3})?",
    flags=re.IGNORECASE,
)
HOT_FWD_RE = re.compile(
    r"(?:гвс|горяч\w*(?:\s+вод\w*)?)(?:\s*[:=\-–]\s*|\s+)(\d{1,5})(?:[.,]\d{1,3})?",
    flags=re.IGNORECASE,
)
HOT_REV_RE = re.compile(
    r"\b(\d{1,5})(?:[.,]\d{1,3})?\s*(?:куб\w*\.?\s*)?(?:гвс|горяч\w*)",
    flags=re.IGNORECASE,
)
COLD_FWD_RE = re.compile(
    r"(?:хвс|холодн\w*(?:\s+вод\w*)?)(?:\s*[:=\-–]\s*|\s+)(\d{1,5})(?:[.,]\d{1,3})?",
    flags=re.IGNORECASE,
)
COLD_REV_RE = re.compile(
    r"\b(\d{1,5})(?:[.,]\d{1,3})?\s*(?:куб\w*\.?\s*)?(?:хвс|холодн\w*)",
    flags=re.IGNORECASE,
)

KITCHEN_RE = re.compile(r"\bкухн\w*", flags=re.IGNORECASE)
BATH_RE = re.compile(r"\bванн\w*", flags=re.IGNORECASE)

PAYMENT_RE = re.compile(
    r"(?:\b\d[\d\s.,]{0,10}\s*(?:руб\.?|р\.|₽)|\b(?:оплат\w*|заплат\w*|отдал\w*|перевел\w*|квитанц\w*|коммунальн\w*|нриц|рир\b|жкх)\b)",
    flags=re.IGNORECASE,
)

HUB_LINE_RE = re.compile(r"^\s*\[\[([^\]|]+)(?:\|[^\]]+)?\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
DATE_ONLY_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
DATE_BLOCK_START_RE = re.compile(r"^\s*(?:\[\[(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]+)?\]\]|(\d{2}\.\d{2}\.\d{4}))\s*$")
TREE_ENTRY_RE = re.compile(r"^\t{2,}(?:[-*]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*[-–:]?\s*(.+)$")
YEAR_LINE_RE = re.compile(r"^20\d{2}\s*$")
MONTH_LINE_RE = re.compile(r"^\t([А-Яа-яЁё]+)\s*$")
MONTH_NAMES_LOW = {v.lower() for v in MONTHS_RU.values()}

TASK_OR_BULLET_PREFIX_RE = re.compile(
    r"^\s*(?:[-*–•]|\d+\.)?\s*(?:\[[ xX/\-]\]\s*)?(?:(?:⏸\ufe0f?|🟥|✅)\s*)?"
)
LIST_ITEM_LINE_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.|⏸\ufe0f?|🟥)\s+")
TAIL_MANUAL_RE = re.compile(r"(?:\s*\*?\(добавлено вручную[^)]*\)\*?)+", flags=re.IGNORECASE)
HTML_MARKER_ONLY_RE = re.compile(r"^\s*<!--\s*[A-Z0-9_]+\s*-->\s*$")
EQUALS_DIVIDER_RE = re.compile(r"^\s*={3,}\s*$")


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


def sanitize_human_text(text: str) -> str:
    if not text:
        return ""
    cleaned = UNREADABLE_CHARS_RE.sub("", text)
    return cleaned.replace("\u00a0", " ")


def is_unreadable_or_code_line(text: str) -> bool:
    if not text or not text.strip():
        return False
    raw_clean = sanitize_human_text(text).strip()
    if HTML_MARKER_ONLY_RE.match(raw_clean) or EQUALS_DIVIDER_RE.match(raw_clean):
        return False

    body = TASK_OR_BULLET_PREFIX_RE.sub("", raw_clean).strip()
    body = TAIL_MANUAL_RE.sub("", body).strip()
    if not body:
        return False
    if body.startswith(FENCE) or set(body).issubset(set("`~{}[];")):
        return True

    stripped = body.strip("`").strip()
    if not stripped:
        return True
    if EQUALS_DIVIDER_RE.match(stripped):
        return False
    for rx in CODE_GARBAGE_PATTERNS:
        if rx.search(stripped):
            return True
    return False


def is_savchuka_payment_text(text: str) -> bool:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), sanitize_human_text(text))
    return bool(PAYMENT_RE.search(plain))


def _digits_only(raw: str) -> str:
    return re.sub(r"\D", "", raw or "")


def _fmt_water_5(raw: str) -> str:
    d = _digits_only(raw)
    return f"{int(d):05d}" if d else ""


def parse_savchuka_meters(text: str) -> dict[str, str] | None:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), sanitize_human_text(text))
    plain = DATE_TEXT_RE.sub(" ", plain)
    plain = TIME_RE.sub(" ", plain)

    elec = ""
    m_el = ELEC_RE.search(plain)
    if m_el:
        elec = _digits_only(m_el.group(1))

    k_m = KITCHEN_RE.search(plain)
    b_m = BATH_RE.search(plain)
    zones: list[tuple[int, str]] = []
    if k_m:
        zones.append((k_m.start(), "kitchen"))
    if b_m:
        zones.append((b_m.start(), "bath"))
    zones.sort(key=lambda pair: pair[0])

    segs = {"kitchen": "", "bath": ""}
    for idx, (start_pos, zname) in enumerate(zones):
        end_pos = zones[idx + 1][0] if idx + 1 < len(zones) else len(plain)
        segs[zname] = plain[start_pos:end_pos]

    def grab_water(seg: str, fwd_rx: re.Pattern, rev_rx: re.Pattern) -> str:
        if not seg:
            return ""
        m = fwd_rx.search(seg) or rev_rx.search(seg)
        return _fmt_water_5(m.group(1)) if m else ""

    fields = {
        "elec": elec,
        "k_hot": grab_water(segs["kitchen"], HOT_FWD_RE, HOT_REV_RE),
        "k_cold": grab_water(segs["kitchen"], COLD_FWD_RE, COLD_REV_RE),
        "b_hot": grab_water(segs["bath"], HOT_FWD_RE, HOT_REV_RE),
        "b_cold": grab_water(segs["bath"], COLD_FWD_RE, COLD_REV_RE),
    }
    water_found = sum(1 for k in ("k_hot", "k_cold", "b_hot", "b_cold") if fields[k])
    if not elec and water_found < 2:
        return None
    return fields


def render_savchuka_meters_block(day_str: str, fields: dict[str, str]) -> str:
    return "\n".join(
        [
            f"[[{day_str}]]",
            SAVCHUKA_ADDRESS,
            "Электроэнергия:",
            fields.get("elec") or "не указано",
            "Вода:",
            f"кухня: горячая вода {fields.get('k_hot') or 'не указано'}",
            f"холодная вода {fields.get('k_cold') or 'не указано'}",
            f"ванная: горячая вода {fields.get('b_hot') or 'не указано'}",
            f"холодная вода {fields.get('b_cold') or 'не указано'}",
        ]
    )


def format_savchuka_meters_block(day_str: str, text: str) -> str | None:
    fields = parse_savchuka_meters(text)
    if not fields:
        return None
    return render_savchuka_meters_block(day_str, fields)


def _extract_existing_block_fields(block_lines: list[str]) -> dict[str, str]:
    out = {"elec": "", "k_hot": "", "k_cold": "", "b_hot": "", "b_cold": ""}
    zone = ""
    for i, ln in enumerate(block_lines):
        low = ln.strip().lower()
        if low.startswith("электроэнергия") and i + 1 < len(block_lines):
            nxt = block_lines[i + 1].strip()
            if nxt.isdigit():
                out["elec"] = nxt
        if low.startswith("кухня:"):
            zone = "k"
        elif low.startswith("ванная:"):
            zone = "b"
        if zone == "k":
            if "горячая вода" in low:
                m = re.search(r"(\d{1,5})", low)
                if m:
                    out["k_hot"] = _fmt_water_5(m.group(1))
            elif "холодная вода" in low:
                m = re.search(r"(\d{1,5})", low)
                if m:
                    out["k_cold"] = _fmt_water_5(m.group(1))
        elif zone == "b":
            if "горячая вода" in low:
                m = re.search(r"(\d{1,5})", low)
                if m:
                    out["b_hot"] = _fmt_water_5(m.group(1))
            elif "холодная вода" in low:
                m = re.search(r"(\d{1,5})", low)
                if m:
                    out["b_cold"] = _fmt_water_5(m.group(1))
    return out


def _is_hub_line(ln: str) -> bool:
    m = HUB_LINE_RE.match(ln)
    if not m:
        return False
    inner = m.group(1).split("/")[-1].strip()
    return not bool(DATE_ONLY_RE.match(inner))


def insert_savchuka_meters_block(body: str, day_str: str, block_md: str) -> str | None:
    lines = body.splitlines()
    date_re = re.compile(rf"^\s*\[\[{re.escape(day_str)}\]\]\s*$")

    existing_idx = next((i for i, ln in enumerate(lines) if date_re.match(ln)), None)
    if existing_idx is not None:
        end_idx = existing_idx + 1
        while end_idx < len(lines) and lines[end_idx].strip() and not DATE_BLOCK_START_RE.match(lines[end_idx]):
            end_idx += 1
        old_block = lines[existing_idx:end_idx]
        old_fields = _extract_existing_block_fields(old_block)
        new_fields = _extract_existing_block_fields(block_md.splitlines())
        merged = {k: (new_fields[k] or old_fields[k]) for k in old_fields}
        if merged == old_fields:
            return None
        lines[existing_idx:end_idx] = render_savchuka_meters_block(day_str, merged).splitlines()
        return "\n".join(lines).rstrip() + "\n"

    ins_idx = 0
    while ins_idx < len(lines) and (not lines[ins_idx].strip() or _is_hub_line(lines[ins_idx])):
        ins_idx += 1

    head_part = "\n".join(lines[:ins_idx]).rstrip()
    tail_part = "\n".join(lines[ins_idx:]).lstrip("\r\n")
    parts = [p for p in (head_part, block_md.strip(), tail_part) if p and p.strip()]
    return "\n\n".join(parts).rstrip() + "\n"


def insert_savchuka_flat_note(body: str, day_str: str, polished: str) -> str:
    lines = body.splitlines()
    ins_idx = 0
    while ins_idx < len(lines) and (not lines[ins_idx].strip() or _is_hub_line(lines[ins_idx])):
        ins_idx += 1
    entry = f"[[{day_str}]] - {polished.strip()}"
    head_part = "\n".join(lines[:ins_idx]).rstrip()
    tail_part = "\n".join(lines[ins_idx:]).lstrip("\r\n")
    parts = [p for p in (head_part, entry, tail_part) if p and p.strip()]
    return "\n\n".join(parts).rstrip() + "\n"


def repair_savchuka_note(cfg, vindex: FullVaultIndex, apply: bool = False) -> dict:
    sav_path = vindex.find_note("Савчука")
    if not sav_path or not sav_path.exists():
        return {"found": False, "updated": False}

    raw = sav_path.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)
    lines = body.splitlines()

    first_std_idx = next((i for i, ln in enumerate(lines) if DATE_BLOCK_START_RE.match(ln)), len(lines))
    top_lines = lines[:first_std_idx]
    tail_lines = lines[first_std_idx:]

    hub_lines: list[str] = []
    tree_entries: list[tuple[date, str, str]] = []
    other_top_lines: list[str] = []

    idx = 0
    while idx < len(top_lines):
        ln = top_lines[idx]
        s = ln.strip()
        if not s:
            idx += 1
            continue
        if _is_hub_line(ln) and not tree_entries:
            hub_lines.append(ln.rstrip())
            idx += 1
            continue
        if YEAR_LINE_RE.match(ln):
            idx += 1
            continue
        mm = MONTH_LINE_RE.match(ln)
        if mm and mm.group(1).strip().lower() in MONTH_NAMES_LOW:
            idx += 1
            continue
        tm = TREE_ENTRY_RE.match(ln)
        if tm:
            d_raw = tm.group(1) or tm.group(2)
            dt = parse_note_date(d_raw, cfg.date_format) or date.today()
            parts = [tm.group(3).strip()]
            scan = idx + 1
            while scan < len(top_lines):
                nxt = top_lines[scan]
                if not nxt.strip() or YEAR_LINE_RE.match(nxt) or MONTH_LINE_RE.match(nxt) or TREE_ENTRY_RE.match(nxt):
                    break
                if nxt.startswith("\t\t\t") or nxt.startswith("      "):
                    parts.append(nxt.strip())
                    scan += 1
                    continue
                break
            tree_entries.append((dt, d_raw, " ".join(parts).strip()))
            idx = scan
            continue
        other_top_lines.append(ln)
        idx += 1

    meter_blocks: list[str] = []
    moved_payments: list[str] = []
    kept_non_meter: list[str] = []

    from bricks.domain_router import _write_domain_entry_to_file

    pay_path = vindex.find_note("Коммунальные платежи")
    for dt, d_str, entry_txt in sorted(tree_entries, key=lambda x: x[0], reverse=True):
        blk = format_savchuka_meters_block(d_str, entry_txt)
        if blk:
            if not re.search(rf"^\s*\[\[{re.escape(d_str)}\]\]\s*$", "\n".join(tail_lines), flags=re.MULTILINE):
                meter_blocks.append(blk)
        elif is_savchuka_payment_text(entry_txt) and pay_path and pay_path.exists():
            if apply:
                _write_domain_entry_to_file(pay_path, "year_month_tree", dt, d_str, sanitize_human_text(entry_txt))
            moved_payments.append(f"[[{d_str}]] {entry_txt}")
        else:
            kept_non_meter.append(f"[[{d_str}]] - {sanitize_human_text(entry_txt)}")

    parts: list[str] = []
    if hub_lines:
        parts.append("\n".join(hub_lines))
    for mb in meter_blocks:
        parts.append(mb)
    if other_top_lines:
        parts.append("\n".join(other_top_lines).strip())
    if kept_non_meter:
        parts.append("\n".join(kept_non_meter).strip())
    if tail_lines:
        parts.append("\n".join(tail_lines).strip())

    new_body = sanitize_human_text("\n\n".join(p for p in parts if p and p.strip()).rstrip() + "\n")
    new_raw = (fm + new_body) if fm else new_body

    updated = new_raw != raw
    if apply and updated:
        backup_file(sav_path, tag="savchuka_fmt")
        atomic_write_text(sav_path, new_raw)
        log.info("[SAVCHUKA] Савчука.md обновлена (блоков счетчиков: %d, оплат перенесено: %d)", len(meter_blocks), len(moved_payments))

    return {
        "found": True,
        "path": str(sav_path),
        "updated": updated,
        "meter_blocks_formatted": len(meter_blocks),
        "moved_payments": moved_payments,
        "preview": new_body.splitlines()[:28],
    }


def _clean_note_unreadable(path: Path, is_registry: bool, apply: bool) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)
    lines = body.splitlines()

    # Определяем только парные настоящие кодовые блоки, исключая сломанные строки с "добавлено вручную"
    fence_indices = [
        i for i, ln in enumerate(lines)
        if ln.lstrip().startswith(FENCE)
        and "добавлено вручную" not in ln.lower()
        and "⏸" not in ln
    ]
    valid_fence_set = set(fence_indices[: (len(fence_indices) // 2) * 2])

    out: list[str] = []
    removed_code = 0
    cleaned_chars = 0
    in_fence = False

    for i, ln in enumerate(lines):
        if i in valid_fence_set:
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue

        is_item = bool(LIST_ITEM_LINE_RE.match(ln))
        if (is_registry or is_item) and is_unreadable_or_code_line(ln):
            removed_code += 1
            continue

        san = sanitize_human_text(ln)
        if san != ln:
            cleaned_chars += 1
        out.append(san)

    new_body = "\n".join(out).rstrip() + "\n"
    new_raw = (fm + new_body) if fm else new_body
    if apply and new_raw != raw:
        backup_file(path, tag="sanitize_code")
        atomic_write_text(path, new_raw)
    return removed_code, cleaned_chars


def clean_unreadable_from_vault(cfg, vindex: FullVaultIndex, apply: bool = False) -> dict:
    targets: list[tuple[Path, bool]] = []
    seen: set[Path] = set()

    def add_target(p: Path | None, is_reg: bool) -> None:
        if p and p.exists():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append((p, is_reg))

    add_target(vindex.find_note("Контроль и отложенные задачи"), True)
    for _, md in vindex.regular_notes:
        low_stem = md.stem.lower()
        if "контроль и отложенные задачи" in low_stem:
            add_target(md, True)
        elif low_stem.startswith("неделя с "):
            add_target(md, False)

    for md in sorted(cfg.daily_dir.glob("*.md")):
        add_target(md, False)

    total_code = 0
    total_chars = 0
    touched: list[str] = []

    for p, is_reg in targets:
        rc, cc = _clean_note_unreadable(p, is_registry=is_reg, apply=apply)
        if rc or cc:
            total_code += rc
            total_chars += cc
            touched.append(f"{p.name} (удалено строк кода: {rc}, очищено спецсимволов: {cc})")

    return {
        "files_checked": len(targets),
        "total_code_removed": total_code,
        "total_chars_cleaned": total_chars,
        "touched": touched,
    }


def _print_today_paused_preview(cfg) -> None:
    today_path = cfg.daily_dir / f"{date.today().strftime(cfg.date_format)}.md"
    if not today_path.exists():
        return
    lines = today_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    start = next((i for i, ln in enumerate(lines) if "отложенные задачи" in ln.lower()), None)
    if start is None:
        return
    print(f"\n=== 3. КОНТРОЛЬ РАЗДЕЛА 'Отложенные задачи' В {today_path.name} ===", flush=True)
    for idx in range(start, min(len(lines), start + 18)):
        ln = lines[idx]
        if idx > start and ln.lstrip().startswith("##"):
            break
        print(f"  {idx + 1:3d} | {ln}", flush=True)


def run_selftest() -> None:
    # 1. Эталонный разбор записи от 16.12.2026
    sample_16 = "[[Показания счетчиков]] (19:13): электричество 34 159; [[кухня]]: ХВС 57, ГВС 28; ванная: ГВС 148, ХВС 270."
    blk = format_savchuka_meters_block("16.12.2026", sample_16)
    expected = (
        "[[16.12.2026]]\n"
        "Савчука, д. 8, кв. 46:\n"
        "Электроэнергия:\n"
        "34159\n"
        "Вода:\n"
        "кухня: горячая вода 00028\n"
        "холодная вода 00057\n"
        "ванная: горячая вода 00148\n"
        "холодная вода 00270"
    )
    assert blk == expected, f"Ошибка эталона 16.12.2026:\n{blk}"

    # 2. Обратный порядок слов и дробные показания
    sample_rev = "свет 34200,7 кВт; кухня: 57.300 холодная, 29,4 горячая; ванная: 149,1 ГВС, 271.25 ХВС"
    f_rev = parse_savchuka_meters(sample_rev)
    assert f_rev == {"elec": "34200", "k_hot": "00029", "k_cold": "00057", "b_hot": "00149", "b_cold": "00271"}, f"Ошибка дробных/обратного порядка: {f_rev}"

    # 3. Слияние двух сообщений за один день
    base_body = "[[уборк]]а\n[[Коммунальные платежи]]\n\n[[20.09.2026]]\nСавчука, д. 8, кв. 46:\n"
    b1 = format_savchuka_meters_block("17.12.2026", "электричество 34210")
    after_1 = insert_savchuka_meters_block(base_body, "17.12.2026", b1)
    assert after_1 and "34210" in after_1 and "не указано" in after_1
    b2 = format_savchuka_meters_block("17.12.2026", "кухня: ХВС 58, ГВС 29; ванная: ГВС 149, ХВС 271")
    after_2 = insert_savchuka_meters_block(after_1, "17.12.2026", b2)
    assert after_2 and "34210" in after_2 and "00058" in after_2 and "не указано" not in after_2
    assert insert_savchuka_meters_block(after_2, "17.12.2026", b2) is None, "Повторная вставка должна быть идемпотентной"

    # 4. Классификация оплаты vs прочего факта
    assert is_savchuka_payment_text("Отдал Катерине 5 100 руб. за коммунальные услуги") is True
    assert is_savchuka_payment_text("Помыл полы и вынес мусор") is False

    # 5. Точность детектора мусора по строкам 308-316 со скриншота 17.12.2026
    must_remove = [
        "- ⏸️ ```dataviewjs *(добавлено вручную 14.12.2026)*",
        "- ⏸️ `dataviewjs *(добавлено вручную 14.12.2026)*`",
        "- ⏸️ // tomorrow-nav-footer *(добавлено вручную 14.12.2026)*",
        "- ⏸️ const p = dv.current(); *(добавлено вручную 14.12.2026)*",
        "- ⏸️ const m = p.file.name.match(/^(\\d{2}).(\\d{2}).(\\d{4})/); *(добавлено вручную 14.12.2026)*",
        "- ⏸️ const dt = (p.date && typeof p.date.plus === \"function\") ? p.date : (typeof p.date === \"string\" && /^\\d{4}-\\d{2}-\\d{2}/.test(p.date)?dv.date(p.date) : null); *(добавлено вручную 14.12.2026)*",
        "- ⏸️ if (dt) { *(добавлено вручную 14.12.2026)*",
        "- ⏸️ if (dt) { *(добавлено вручную 14.12.2026)* *(добавлено вручную 15.12.2026)*",
        "- ⏸️ ``` *(добавлено вручную 14.12.2026)*",
    ]
    for ln in must_remove:
        assert is_unreadable_or_code_line(ln) is True, f"Не распознан код: {ln}"

    must_keep = [
        "- ⏸️ [[Мои правовые и судебные дела]]: подготовить пакет документов",
        "- ⏸️ [[Gemini]] [[аккаунт Google]] *(добавлено вручную 14.12.2026)*",
        "<!-- CAR_MAINTENANCE_START -->",
        "<!-- FSSP_SYNC_END -->",
        "======",
    ]
    for ln in must_keep:
        assert is_unreadable_or_code_line(ln) is False, f"Ложное срабатывание на валидной строке: {ln}"

    # 6. Очистка нечитаемых символов с сохранением эмодзи
    dirty = "Тест\u200b\ufeff\ufffd строки\u00a0с 🔧"
    assert sanitize_human_text(dirty) == "Тест строки с 🔧"
    print("[SELFTEST savchuka_and_sanitizer] PASS (все контрольные проверки пройдены).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Эталонный формат Савчука и очистка нечитаемых символов/кода")
    parser.add_argument("--selftest", action="store_true", help="Запустить встроенные автотесты без изменения Vault")
    parser.add_argument("--apply", action="store_true", help="Применить изменения к Vault")
    args = parser.parse_args()

    if args.selftest:
        run_selftest()
        return

    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)

        sav_res = repair_savchuka_note(cfg, vindex, apply=args.apply)
        print("=== 1. ПРИВЕДЕНИЕ САВЧУКА К ФОРМАТУ 20.09.2026 ===", flush=True)
        print(f"– файл: {sav_res.get('path', 'не найден')} | обновлен: {sav_res.get('updated')}", flush=True)
        print(f"– отформатировано блоков счетчиков: {sav_res.get('meter_blocks_formatted', 0)}", flush=True)
        if sav_res.get("moved_payments"):
            print(f"– перенесено оплат в Коммунальные платежи.md: {len(sav_res['moved_payments'])}", flush=True)
        print("– предпросмотр начала Савчука.md:", flush=True)
        for i, ln in enumerate(sav_res.get("preview") or [], start=1):
            print(f"  {i:2d} | {ln}", flush=True)

        san_res = clean_unreadable_from_vault(cfg, vindex, apply=args.apply)
        print("\n=== 2. ОЧИСТКА НЕЧИТАЕМЫХ СИМВОЛОВ И ОБРЫВКОВ КОДА ===", flush=True)
        print(
            f"– проверено файлов: {san_res['files_checked']} | удалено строк кода: {san_res['total_code_removed']} | очищено спецсимволов: {san_res['total_chars_cleaned']}",
            flush=True,
        )
        for t in san_res["touched"]:
            print(f"  – {t}", flush=True)

        _print_today_paused_preview(cfg)


if __name__ == "__main__":
    main()
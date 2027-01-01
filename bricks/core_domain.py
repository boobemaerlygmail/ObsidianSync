from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text

# ==============================================================================
# CORE_DOMAIN v1.1 (Релиз v7.1 — Чистая общая шина [ЯДРА], 0 PII)
# Единый источник: CoreContext (DI), State Machine, VaultSnapshot (IR),
# PALGuard и PII Static Lint Gate.
# ==============================================================================

MONTHS_RU: dict[int, str] = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}

CHECKBOX_RE = re.compile(r"^([ \t]*-\s*)\[([ xX/\-])\]\s+(.+)$")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]")
REASON_TAG_RE = re.compile(r"(#причина/[^\s,;)\]]+)", flags=re.IGNORECASE)
WAITING_HINT_RE = re.compile(
    r"(?:⏸|\bожида\w*|\bнапомнить\b|\bждет\b|\bждем\b|\bждём\b|\bпроконтролировать\b)",
    flags=re.IGNORECASE,
)

COACH_START = "<!-- OPERATOR_COACH_START -->"
COACH_END = "<!-- OPERATOR_COACH_END -->"
CASCADE_START = "<!-- GOAL_CASCADE_START -->"
CASCADE_END = "<!-- GOAL_CASCADE_END -->"

SKIP_SECTION_RE = re.compile(
    r"(?:задачи\s+и\s+планы|сводка\s+изменен|невыполненные\s+задачи|отложенные\s+задачи|"
    r"оптимальный\s+план\s+дня|главный\s+фокус\s+дня|единый\s+батч\s+логистики|"
    r"узкое\s+место|своевременные\s+корректировки|каскад\s+целей|сквозная\s+проверка)",
    flags=re.IGNORECASE,
)


class TaskState(str, Enum):
    PLANNED = "PLANNED"
    ACTIVE = "ACTIVE"
    DONE = "DONE"
    CANCELLED = "CANCELLED"
    DEFERRED = "DEFERRED"
    WAITING = "WAITING"


@dataclass
class TaskRecord:
    uid: str
    horizon: str
    file_name: str
    line: int
    indent: int
    raw: str
    clean: str
    state: TaskState
    reason_tag: str = ""
    in_cascade: bool = False
    is_sub: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "horizon": self.horizon,
            "file": self.file_name,
            "line": self.line,
            "state": self.state.value,
            "clean": self.clean,
            "reason_tag": self.reason_tag,
            "in_cascade": self.in_cascade,
            "is_sub": self.is_sub,
        }


@dataclass
class CoreContext:
    """Dependency Injection контейнер [ЯДРА] — исключает мутацию глобальных переменных."""
    vault_root: Path
    daily_dir: Path
    goals_dir: Path
    handoff_dir: Path
    date_format: str = "%d.%m.%Y"
    profile: dict[str, Any] = field(default_factory=dict)
    vindex: Any = None
    finance_index_path: Optional[Path] = None
    finance_audit_md_path: Optional[Path] = None

    @classmethod
    def from_legacy(
        cls,
        cfg: Any,
        vindex: Any,
        profile: Optional[dict[str, Any]] = None,
        handoff_dir: Optional[Path] = None,
    ) -> "CoreContext":
        base_ho = handoff_dir or (Path(__file__).resolve().parent.parent / "handoff")
        vroot = Path(getattr(cfg, "vault_root", base_ho.parent))
        ddir = Path(getattr(cfg, "daily_dir", vroot / "Дневник"))
        gdir = Path(getattr(cfg, "goals_dir", vroot / "Цели"))
        fmt = str(getattr(cfg, "date_format", "%d.%m.%Y"))
        f_idx = base_ho / "finance_meta_index.json"
        f_md = base_ho / "finance_audit_report.md"
        return cls(
            vault_root=vroot,
            daily_dir=ddir,
            goals_dir=gdir,
            handoff_dir=base_ho,
            date_format=fmt,
            profile=profile or {},
            vindex=vindex,
            finance_index_path=f_idx if f_idx.exists() else None,
            finance_audit_md_path=f_md if f_md.exists() else None,
        )

    def find_day_note(self, dt: date) -> Optional[Path]:
        d_str = dt.strftime(self.date_format)
        if self.vindex is not None:
            dated = getattr(self.vindex, "dated_notes", {}) or {}
            p = dated.get(dt) or dated.get(d_str)
            if p and Path(p).exists():
                return Path(p)
        for cand in (self.daily_dir / f"{d_str}.md", self.vault_root / "Дневник" / f"{d_str}.md"):
            if cand.exists():
                return cand
        return None

    def find_note(self, name: str) -> Optional[Path]:
        if self.vindex is not None and hasattr(self.vindex, "find_note"):
            p = self.vindex.find_note(name)
            if p and Path(p).exists():
                return Path(p)
        for base in (self.goals_dir, self.daily_dir, self.vault_root):
            cand = base / f"{name}.md"
            if cand.exists():
                return cand
        return None


def strip_md(text: str) -> str:
    t = WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1) or "").strip(), text or "")
    t = re.sub(r"\s*\*?\(из\s+\d{2}\.\d{2}\.\d{4}\)\*?", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*\*?\(автозакрыто[^*\n]*\)\*?", "", t, flags=re.IGNORECASE)
    t = re.sub(r"✅\s*\d{4}-\d{2}-\d{2}", "", t)
    t = re.sub(r"[*_`~]", "", t)
    t = re.sub(r"\s+\^t\d+\b", "", t)
    return re.sub(r"\s+", " ", t).strip()


def norm_key(text: str) -> str:
    s = strip_md(text).lower().replace("ё", "е")
    s = REASON_TAG_RE.sub("", s)
    s = re.sub(r"[^а-яa-z0-9]+", " ", s).strip()
    return s[:72]


def stable_uid(horizon: str, clean_text: str) -> str:
    seed = f"{horizon}|{norm_key(clean_text)}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def classify_task_state(mark: str, clean_body: str) -> tuple[TaskState, str]:
    m = (mark or " ").lower()
    rm = REASON_TAG_RE.search(clean_body)
    reason = rm.group(1) if rm else ""
    if m == "x":
        return TaskState.DONE, reason
    if m == "-":
        return TaskState.CANCELLED, reason
    if m == "/":
        return TaskState.ACTIVE, reason
    if reason:
        return TaskState.DEFERRED, reason
    if WAITING_HINT_RE.search(clean_body):
        return TaskState.WAITING, ""
    return TaskState.PLANNED, ""


def parse_markdown_checkboxes(
    raw_text: str,
    horizon: str,
    file_name: str,
    include_cascade: bool = False,
) -> list[TaskRecord]:
    records: list[TaskRecord] = []
    in_code = False
    in_coach = False
    in_cascade = False
    skip_sec = False
    last_parent_line = -100
    last_parent_indent = 0

    for idx, ln in enumerate(raw_text.splitlines(), 1):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if COACH_START in st:
            in_coach = True
            continue
        if COACH_END in st:
            in_coach = False
            continue
        if CASCADE_START in st:
            in_cascade = True
            continue
        if CASCADE_END in st:
            in_cascade = False
            continue
        if in_coach or (in_cascade and not include_cascade):
            continue
        if st.startswith("#"):
            skip_sec = bool(SKIP_SECTION_RE.search(st)) and not in_cascade
            continue
        if skip_sec:
            continue

        m = CHECKBOX_RE.match(ln)
        if not m:
            continue
        indent = len(ln) - len(ln.lstrip(" \t"))
        mark = m.group(2)
        body = m.group(3).strip()
        clean = strip_md(body)
        if not clean:
            continue
        state, reason = classify_task_state(mark, clean)
        is_sub = (indent > last_parent_indent) and ((idx - last_parent_line) <= 8)
        if not is_sub:
            last_parent_line = idx
            last_parent_indent = indent
        records.append(
            TaskRecord(
                uid=stable_uid(horizon, clean),
                horizon=horizon,
                file_name=file_name,
                line=idx,
                indent=indent,
                raw=ln.strip(),
                clean=clean,
                state=state,
                reason_tag=reason,
                in_cascade=in_cascade,
                is_sub=is_sub,
            )
        )
    return records


def build_vault_snapshot(ctx: CoreContext, ref_day: Optional[date] = None, save_ir: bool = True) -> dict[str, Any]:
    today = ref_day or date.today()
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    nm_y, nm_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    strat_year = nm_y if (today.month == 12 and today.day >= 20 and ctx.find_note(f"План на {nm_y} год")) else today.year

    week_name = f"неделя с {mon.strftime(ctx.date_format)} по {sun.strftime(ctx.date_format)}"
    cur_month_name = f"План на {MONTHS_RU[today.month]} {today.year}"
    next_month_name = f"План на {MONTHS_RU[nm_m]} {nm_y}"
    year_name = f"План на {strat_year} год"

    nodes = {
        "day": ctx.find_day_note(today),
        "week": ctx.find_note(week_name),
        "current_month": ctx.find_note(cur_month_name),
        "next_month": ctx.find_note(next_month_name),
        "year": ctx.find_note(year_name),
        "age_55": ctx.find_note("Цели на 55 лет"),
        "age_70": ctx.find_note("Цели на 70 лет"),
        "age_90": ctx.find_note("Цели на 90 лет"),
    }

    tasks_by_horizon: dict[str, list[dict[str, Any]]] = {}
    state_counts: dict[str, int] = {s.value: 0 for s in TaskState}

    for h_key, path in nodes.items():
        if not path or not path.exists():
            tasks_by_horizon[h_key] = []
            continue
        raw = path.read_text(encoding="utf-8-sig", errors="ignore")
        recs = parse_markdown_checkboxes(raw, horizon=h_key, file_name=path.name, include_cascade=False)
        tasks_by_horizon[h_key] = [r.to_dict() for r in recs]
        for r in recs:
            state_counts[r.state.value] += 1

    snapshot = {
        "schema_version": "7.1",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ref_day": str(today),
        "files": {k: (str(p.name) if p else None) for k, p in nodes.items()},
        "state_counts": state_counts,
        "total_tasks_indexed": sum(state_counts.values()),
        "tasks_by_horizon": tasks_by_horizon,
    }

    if save_ir:
        ctx.handoff_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(ctx.handoff_dir / "core_ir_ssot.json", json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    return snapshot


class PALGuard:
    """Единый контроллер арифметических и логических инвариантов (Critical Audit v4.0)."""

    def __init__(self) -> None:
        self.checks: dict[str, bool] = {}

    def assert_check(self, name: str, condition: bool) -> bool:
        self.checks[name] = bool(condition)
        return bool(condition)

    @property
    def passed(self) -> bool:
        return all(self.checks.values()) if self.checks else True

    def report(self) -> dict[str, Any]:
        return {"passed": self.passed, "checks": dict(self.checks)}


def run_pii_static_lint(file_paths: list[Path], forbidden_tokens: list[str]) -> dict[str, Any]:
    clean_tokens = [t.strip() for t in (forbidden_tokens or []) if t and len(t.strip()) >= 3]
    if not clean_tokens:
        return {"passed": True, "files_scanned": 0, "violations_count": 0, "violations": []}
    rx = re.compile("|".join(re.escape(t) for t in clean_tokens), flags=re.IGNORECASE)
    violations: list[dict[str, Any]] = []
    scanned = 0
    for p in file_paths:
        if not p.exists():
            continue
        scanned += 1
        for i, ln in enumerate(p.read_text(encoding="utf-8-sig", errors="ignore").splitlines(), 1):
            hits = rx.findall(ln)
            if hits:
                violations.append({"file": p.name, "line": i, "tokens": sorted(set(h.lower() for h in hits))})
    return {
        "passed": (len(violations) == 0),
        "files_scanned": scanned,
        "violations_count": len(violations),
        "violations": violations,
    }

# V76_AUTOLINK_AND_MARKERLESS_PLAN: авто-ссылки (длинные заметки первыми), обрезка без разрыва слов и работа с секцией «## План дня» без HTML-комментариев
_PLAN_DAY_HDR_RE_V76 = re.compile(r"^##[ \t]+(?:🚀\s*)?(?:План дня|Оптимальный план дня)\b[^\r\n]*$", flags=re.MULTILINE)
_NEXT_H2_RE_V76 = re.compile(r"^##[ \t]+", flags=re.MULTILINE)
_PROTECT_LINK_RE_V76 = re.compile(r"(\[\[[^\]]+\]\]|`[^`]+`|https?://\S+)")
_SKIP_AUTOLINK_STEM_RE_V76 = re.compile(
    r"^(?:\d{2}\.\d{2}\.\d{4}(?:\s*[-–]\s*харада)?$|неделя\s+с\s+|план\s+на\s+|"
    r"анализ\s+|итоги\s+|движение\s+финансов|расходы\s+в\s+|.*(?:шаблон|template|handoff|инструкц))",
    flags=re.IGNORECASE,
)
_GENERIC_CAP_EXCLUDE_V76 = {
    "проблема", "главное", "сводка", "проверка", "сегодня", "утро", "вечер", "план",
    "помощь", "задачи", "задача", "работа", "время", "дела", "режим", "ориентир",
    "поправка", "контроль", "резерв", "вопрос", "принцип", "система", "проект",
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
    "январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
    "сентябрь", "октябрь", "ноябрь", "декабрь", "купить", "сделать", "проверить",
    "повторяющаяся", "принять", "напомнить", "выделить", "описать", "набросать",
    "определить", "свободное", "зависшие", "проконтролировать",
}

SKIP_SECTION_RE = re.compile(
    r"(?:задачи\s+и\s+планы|сводка\s+изменен|невыполненные\s+задачи|отложенные\s+задачи|"
    r"план\s+дня\b|оптимальный\s+план\s+дня|главное\s+на\s+сегодня|главный\s+фокус\s+дня|"
    r"дела\s+по\s+пути|единый\s+батч\s+логистики|узкое\s+место|"
    r"корректировка\s+и\s+резервы|своевременные\s+корректировки|каскад\s+целей|сквозная\s+проверка)",
    flags=re.IGNORECASE,
)


def smart_trim(text: str, max_len: int = 160) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-—") + "..."


def strip_day_plan_section(raw_doc: str) -> str:
    txt = (raw_doc or "").replace("\r\n", "\n")
    txt = re.sub(r"<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_START\s*-->[\s\S]*?<!--\s*(?:OPERATOR_COACH|GOAL_CASCADE)_END\s*-->", "", txt)
    m_hdr = _PLAN_DAY_HDR_RE_V76.search(txt)
    if m_hdr:
        after_hdr = txt[m_hdr.end():]
        m_next = _NEXT_H2_RE_V76.search(after_hdr)
        s_end = m_hdr.end() + m_next.start() if m_next else len(txt)
        txt = txt[:m_hdr.start()] + txt[s_end:]
    return txt


def upsert_clean_day_plan_section(raw_doc: str, new_block_md: str) -> str:
    nl = "\r\n" if "\r\n" in raw_doc else "\n"
    txt = (raw_doc or "").replace("\r\n", "\n")
    clean_new = new_block_md.strip()

    m_old = re.search(r"<!--\s*OPERATOR_COACH_START\s*-->[\s\S]*?<!--\s*OPERATOR_COACH_END\s*-->", txt)
    if m_old:
        before = txt[:m_old.start()].replace(COACH_START, "").replace(COACH_END, "").rstrip()
        after = txt[m_old.end():].replace(COACH_START, "").replace(COACH_END, "").lstrip("\n")
        res = (before + "\n\n" + clean_new + ("\n\n" + after if after else "\n")).lstrip("\n")
        return res.replace("\n", nl)

    txt = txt.replace(COACH_START, "").replace(COACH_END, "")
    m_hdr = _PLAN_DAY_HDR_RE_V76.search(txt)
    if m_hdr:
        after_hdr = txt[m_hdr.end():]
        m_next = _NEXT_H2_RE_V76.search(after_hdr)
        s_end = m_hdr.end() + m_next.start() if m_next else len(txt)
        before = txt[:m_hdr.start()].rstrip()
        after = txt[s_end:].lstrip("\n")
        res = (before + "\n\n" + clean_new + ("\n\n" + after if after else "\n")).lstrip("\n")
        return res.replace("\n", nl)

    m_chg = re.search(r"^##[ \t]+.*Сводка изменений за день", txt, flags=re.MULTILINE | re.IGNORECASE)
    if m_chg:
        before = txt[:m_chg.start()].rstrip()
        after = txt[m_chg.start():]
        return (before + "\n\n" + clean_new + "\n\n" + after).replace("\n", nl)
    return (txt.rstrip() + "\n\n" + clean_new + "\n").replace("\n", nl)


def auto_link_known_notes(text: str, vindex: Any) -> str:
    if not text or vindex is None:
        return text
    candidates: list[tuple[str, str, str]] = []
    seen_keys: set[str] = set()
    blacklist = getattr(vindex, "blacklist", set()) or set()
    regular_notes = getattr(vindex, "regular_notes", []) or []
    aliases_map = getattr(vindex, "aliases_by_stem", {}) or {}

    def _classify_key(k: str) -> Optional[str]:
        ks = k.strip()
        if not ks or ks.lower() in blacklist or _SKIP_AUTOLINK_STEM_RE_V76.match(ks):
            return None
        if " " in ks and len(ks) >= 6:
            return "multi"
        if ks.isupper() and len(ks) >= 3 and re.match(r"^[А-ЯЁA-Z0-9]+$", ks):
            return "acronym"
        if len(ks) >= 4 and ks[0].isupper() and re.match(r"^[А-ЯЁ][а-яё\-]{3,}$", ks) and ks.lower() not in _GENERIC_CAP_EXCLUDE_V76:
            return "proper"
        return None

    for item in regular_notes:
        md = item[1] if isinstance(item, tuple) and len(item) >= 2 else item
        stem = getattr(md, "stem", str(md))
        kind = _classify_key(stem)
        if kind and stem.lower() not in seen_keys:
            seen_keys.add(stem.lower())
            candidates.append((stem, stem, kind))
        for al in (aliases_map.get(stem) or []):
            al_s = str(al).strip()
            ak = _classify_key(al_s)
            if ak and al_s.lower() not in seen_keys:
                seen_keys.add(al_s.lower())
                candidates.append((stem, al_s, ak))

    candidates.sort(key=lambda x: len(x[1]), reverse=True)
    low_text = text.lower().replace("ё", "е")
    active: list[tuple[str, re.Pattern]] = []
    for stem, key, kind in candidates:
        k_low = key.lower().replace("ё", "е")
        probe = k_low if len(k_low) <= 4 else k_low[: max(4, len(k_low) - 2)]
        if probe not in low_text:
            continue
        if kind == "multi":
            pat = re.compile(rf"(?<![А-ЯЁа-яёA-Za-z0-9_])({re.escape(key)})(?![А-ЯЁа-яёA-Za-z0-9_])", flags=re.IGNORECASE)
        elif kind == "acronym":
            pat = re.compile(rf"(?<![А-ЯЁа-яёA-Za-z0-9_])({re.escape(key)})(?![А-ЯЁа-яёA-Za-z0-9_])")
        else:
            base = key[:-1] if key[-1].lower() in "аяоеыиуйь" else key
            pat = re.compile(rf"(?<![А-ЯЁа-яёA-Za-z0-9_])({re.escape(base)}[а-яё]{{0,3}})(?![А-ЯЁа-яёA-Za-z0-9_])")
        active.append((stem, pat))

    if not active:
        return text

    out_lines: list[str] = []
    for ln in text.splitlines():
        if ln.lstrip().startswith("#"):
            out_lines.append(ln)
            continue
        cur = ln
        for stem, pat in active:
            parts = _PROTECT_LINK_RE_V76.split(cur)
            changed = False
            for idx in range(0, len(parts), 2):
                seg = parts[idx]
                if not seg:
                    continue
                def _repl(m: re.Match, _st: str = stem) -> str:
                    found = m.group(1)
                    return f"[[{_st}]]" if found == _st else f"[[{_st}|{found}]]"
                new_seg = pat.sub(_repl, seg)
                if new_seg != seg:
                    parts[idx] = new_seg
                    changed = True
            if changed:
                cur = "".join(parts)
        out_lines.append(cur)
    return "\n".join(out_lines)

# V79_CANON_BLOCKLIST_SSOT_ZERO_PII
_BLOCKED_STEMS_CACHE_V79: dict[str, Any] = {"mtime": -1.0, "stems": set()}

def get_blocked_write_stems(project_root: Optional[Path] = None) -> set[str]:
    base = project_root or Path(__file__).resolve().parent.parent
    mp = base / "handoff" / "canonical_storage_map.json"
    try:
        if mp.exists():
            mt = mp.stat().st_mtime
            if mt != _BLOCKED_STEMS_CACHE_V79["mtime"]:
                data = json.loads(mp.read_text(encoding="utf-8-sig"))
                raw_list = data.get("blocked_write_stems") or []
                _BLOCKED_STEMS_CACHE_V79["stems"] = {str(x).strip().lower() for x in raw_list if str(x).strip()}
                _BLOCKED_STEMS_CACHE_V79["mtime"] = mt
            return set(_BLOCKED_STEMS_CACHE_V79["stems"])
    except Exception:
        pass
    return set()

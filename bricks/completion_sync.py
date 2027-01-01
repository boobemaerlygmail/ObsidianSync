from typing import Optional
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from bricks.harada_sync import list_open_harada_items, mark_harada_items_done
from lego_core import (
    FENCE,
    CompletedItemMatch,
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    log,
)

OPEN_TASK_LINE_RE = re.compile(r"^(\s*(?:[-*]|\d+\.)\s+)\[([ xX-])\](\s*.*)$")


@dataclass(frozen=True)
class OpenCandidate:
    item_id: str
    source_kind: str  # "daily" | "week" | "harada"
    file_path: Path | None
    line_idx: int
    text: str


def _scan_markdown_open_tasks(
    text: str,
    file_path: Path,
    source_kind: str,
    prefix: str,
    skip_uncompleted_section: bool = True,
) -> list[OpenCandidate]:
    out: list[OpenCandidate] = []
    in_fence = False
    skip_sec = False
    seq = 1
    for idx, line in enumerate(text.splitlines()):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if re.match(r"^#{1,6}\s+", line):
            skip_sec = (skip_uncompleted_section and ("невыполненн" in line.lower())) or ("уведомления обработки" in line.lower()) or ("сводка изменений" in line.lower()) or ("исчерпывающий ответ" in line.lower()) or ("задачи и планы" in line.lower())
            continue
        if skip_sec:
            continue
        m = OPEN_TASK_LINE_RE.match(line)
        if m and m.group(2) == " " and m.group(3).strip():
            out.append(OpenCandidate(f"{prefix}{seq}", source_kind, file_path, idx, m.group(3).strip()))
            seq += 1
    return out


def collect_open_candidates(
    cfg: Config,
    vindex: FullVaultIndex,
    day: date,
    note_path: Path,
    note_text: str,
) -> list[OpenCandidate]:
    candidates: list[OpenCandidate] = []
    if note_text.strip():
        candidates.extend(_scan_markdown_open_tasks(note_text, note_path, "daily", "D", skip_uncompleted_section=True))

    mon = day - timedelta(days=day.weekday())
    week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
    w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
    if w_path.exists():
        w_text = w_path.read_text(encoding="utf-8-sig", errors="ignore")
        candidates.extend(_scan_markdown_open_tasks(w_text, w_path, "week", "W", skip_uncompleted_section=False))

    h_items = list_open_harada_items(cfg, day)
    for idx, item in enumerate(h_items, start=1):
        label = f"{item['text']} ({item['section']})"
        candidates.append(OpenCandidate(f"H{idx}", "harada", None, item["line_idx"], label))

    return candidates


def format_open_candidates_for_prompt(candidates: list[OpenCandidate]) -> str:
    if not candidates:
        return ""
    lines = [
        "### Открытые задачи дня (D), недели (W) и Квадрата Харады (H):",
        "Если в сообщениях автор прямо сообщил о выполнении пункта ниже, добавь его в completed_items с точным item_id.",
        "Ставь confidence='high' ТОЛЬКО при прямом однозначном подтверждении факта выполнения; при сомнении ставь 'medium'.",
    ]
    for c in candidates:
        lines.append(f"- {c.item_id}: {c.text[:140]}")
    return "\n".join(lines)


def _maybe_run_unified_daily_cycle(cfg: Config, vindex: Optional[FullVaultIndex], day: Optional[date]) -> None:
    if cfg is None or not isinstance(vindex, FullVaultIndex):
        return
    try:
        from bricks.unified_core_orchestrator import run_unified_daily_cycle
        run_unified_daily_cycle(cfg, vindex, ref_day=day, write_notes=True, sync_reminders=True)
    except Exception as exc:
        log.warning("[V71_HOOK] Пропуск run_unified_daily_cycle: %s", exc)


def apply_completions(
    cfg: Config,
    day: date,
    candidates: list[OpenCandidate],
    matches: list[CompletedItemMatch],
    vindex: Optional[FullVaultIndex] = None,
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"done_tasks": [], "done_harada": [], "needs_confirm": []}
    if not cfg.enable_auto_complete or not candidates or not matches:
        _maybe_run_unified_daily_cycle(cfg, vindex, day)
        return result

    id_map = {c.item_id.upper(): c for c in candidates}
    seen_ids: set[str] = set()
    by_file: dict[Path, list[OpenCandidate]] = defaultdict(list)
    harada_indices: list[int] = []

    for m in matches:
        cid = (m.item_id or "").strip().upper()
        if not cid or cid in seen_ids or cid not in id_map:
            continue
        seen_ids.add(cid)
        cand = id_map[cid]
        if m.confidence != "high":
            result["needs_confirm"].append(f"{cand.item_id}: {cand.text[:90]}")
            continue
        if cand.source_kind == "harada":
            harada_indices.append(cand.line_idx)
        elif cand.file_path is not None and cand.file_path.exists():
            by_file[cand.file_path].append(cand)

    for fpath, cands in by_file.items():
        raw = fpath.read_text(encoding="utf-8-sig", errors="ignore")
        lines = raw.splitlines()
        closed_here: list[str] = []
        for cand in sorted(cands, key=lambda x: x.line_idx):
            if 0 <= cand.line_idx < len(lines):
                tm = OPEN_TASK_LINE_RE.match(lines[cand.line_idx])
                if tm and tm.group(2) == " ":
                    lines[cand.line_idx] = f"{tm.group(1)}[x]{tm.group(3)}"
                    closed_here.append(tm.group(3).strip())
        if closed_here:
            backup_file(fpath, tag="complete")
            atomic_write_text(fpath, "\n".join(lines).rstrip() + "\n")
            result["done_tasks"].extend(closed_here)
            log.info("Автоотметка [x] в %s: закрыто %d задач", fpath.name, len(closed_here))

    if harada_indices:
        result["done_harada"].extend(mark_harada_items_done(cfg, day, harada_indices))

    _maybe_run_unified_daily_cycle(cfg, vindex, day)
    return result

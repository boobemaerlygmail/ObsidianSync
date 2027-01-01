# TASK_LC_CLICKABLE_DATES_V1
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from bricks.daily_writer import insert_priority_tasks
from lego_core import (
    Config,
    FullVaultIndex,
    TaskLifecycleAction,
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
    parse_note_date,
    WIKILINK_RE,
)

CONTROL_NOTE_NAME = "Контроль и отложенные задачи.md"
CONTROL_SEC_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Контроль.*$", flags=re.IGNORECASE)
PAUSED_SEC_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Отложенные задачи.*$", flags=re.IGNORECASE)
DONE_SEC_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Снято с контроля.*$", flags=re.IGNORECASE)
TASK_STATE_RE = re.compile(r"^(\s*(?:[-*]|\d+\.)\s+)\[([ xX/\-])\](\s*.*)$")
DUE_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

LEADING_PREFIX_RE = re.compile(r"^(?:[-*•–]|\d+\.)\s*")
LEADING_CHECKBOX_RE = re.compile(r"^\[[ xX/\-]\]\s*")
LEADING_BADGE_RE = re.compile(r"^(?:🟥\s*К|🔴\s*К|🅰️|⏸️?)\s*")
TRAILING_SYSTEM_ITALIC_RE = re.compile(
    r"\s*\*\((?:последние действия|добавлено из дневника|из\s+|ход\s*\(|причина\s*\(|"
    r"условие\s*\(|поставлено|снято|переведено|отложено)(?:[^()*]|\([^()]*\))*\)\*\s*$",
    flags=re.IGNORECASE,
)
TRAILING_SYSTEM_BRACKET_RE = re.compile(
    r"\s*\[(?:ход|причина|условие|поставлено|контроль)[^\]]*\]\s*$",
    flags=re.IGNORECASE,
)
SYSTEM_MIRROR_MARKER_RE = re.compile(
    r"\*\((?:последние действия|добавлено из дневника|ход\s*\(|причина\s*\(|условие\s*\()",
    flags=re.IGNORECASE,
)

# STRICT_CONTROL_AND_AUTO_PAUSED_V2: строгий контроль только по прямой команде оператора + автоперенос невыполненных с проверкой планов недели/будущих дней
CONTROL_REMOVE_CMD_RE = re.compile(
    r"(?:сним\w*|снять|убер\w*|убрать|можно\s+сним\w*|можно\s+убр\w*)\s+(?:[а-яёa-z0-9\-]+\s+){0,5}с\s+контрол\w*|"
    r"(?:с\s+контрол\w*|контрол\w*)\s+(?:[а-яёa-z0-9\-]+\s+){0,3}(?:сним\w*|снять|убер\w*|убрать|снят\w*)",
    flags=re.IGNORECASE,
)
PRIORITY_SEC_HDR_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Приоритетные задачи.*$", flags=re.IGNORECASE | re.MULTILINE)
# STRICT_CONTROL_V2_2: zero-trust проверка текстового ввода оператора + фильтр разовых прошедших событий/пометок
INLINE_OPERATOR_ADJ_RE = re.compile(r"(?:перенес\w*\s+на|отменил\w*|не\s+актуальн\w*|отложено\s+до|деньги\s+не\s+поступил\w*|не\s+удалось|вопрос\s+закрыт)", flags=re.IGNORECASE)
EPHEMERAL_PAST_TASK_RE = re.compile(r"(?:⏰\s*\d{1,2}:\d{2}|на\s+завтрашн\w*\s+день|на\s+обед\b|вечеринк\w*|погладить|отгладить\s+рубах)", flags=re.IGNORECASE)
OPERATOR_ADJ_SUB_RE = re.compile(r"(?:ход\s*\(|причина\s*\(|поставлено на контроль|отложено на паузу|перенесено|условие\s*\()", flags=re.IGNORECASE)

MAX_MIRROR_ITEMS = 50

DEFAULT_REGISTRY_MD = """---
tags:
  - control-tasks
  - lego-system
---
🧭 [[Цели на 55 лет]] -> [[Контроль]]

## 🟥 К Контроль

## ⏸️ Отложенные задачи

## ✅ Снято с контроля и завершено
"""


@dataclass
class LifecycleItem:
    item_id: str          # "C1", "P1"
    bucket: str           # "control" | "paused" | "done"
    line_idx: int         # индекс строки заголовка задачи в файле реестра
    end_idx: int          # индекс последней вложенной строки задачи (включительно)
    title: str            # очищенный канонический текст задачи (с вики-ссылками)
    sub_notes: list[str] = field(default_factory=list)


def strip_canonical_title(text: str) -> str:
    """Детерминированно очищает строку от маркеров, любых чекбоксов [ xX/-], значков и каскадных хвостов *(...)*."""
    s = (text or "").strip()
    for _ in range(40):
        prev = s
        s = LEADING_PREFIX_RE.sub("", s).strip()
        s = LEADING_CHECKBOX_RE.sub("", s).strip()
        s = LEADING_BADGE_RE.sub("", s).strip()
        s = TRAILING_SYSTEM_ITALIC_RE.sub("", s).strip()
        s = TRAILING_SYSTEM_BRACKET_RE.sub("", s).strip()
        if s == prev:
            break
    return s


def canonical_key(text: str) -> str:
    return norm_dedup_key(strip_canonical_title(text))


def is_same_lifecycle_item(a: str, b: str) -> bool:
    from bricks.dedup_core import are_tasks_duplicate
    ok, _ = are_tasks_duplicate(a, b, strict_money=True, strict_people=True)
    return ok


def get_registry_path(cfg: Config, vindex: FullVaultIndex | None = None) -> Path:
    if vindex is not None:
        found = vindex.find_note(Path(CONTROL_NOTE_NAME).stem)
        if found and found.exists():
            return found
    return cfg.goals_dir / CONTROL_NOTE_NAME


def ensure_control_registry(cfg: Config, vindex: FullVaultIndex | None = None) -> Path:
    path = get_registry_path(cfg, vindex)
    if not path.exists():
        cfg.goals_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, DEFAULT_REGISTRY_MD.lstrip("\n"))
        log.info("Создан единый реестр контроля и отложенных задач: %s", path)

    ctrl_root = (vindex.find_note("Контроль") if vindex else None) or (cfg.vault_root / "Контроль.md")
    if ctrl_root and ctrl_root.exists():
        raw_c = ctrl_root.read_text(encoding="utf-8-sig", errors="ignore")
        link_stem = path.stem
        if f"[[{link_stem}]]".lower() not in raw_c.lower():
            backup_file(ctrl_root, tag="ctrl_link")
            atomic_write_text(ctrl_root, raw_c.rstrip() + f"\n\n[[{link_stem}]]\n")
    return path


def _parse_bucket(lines: list[str], start_line: int, end_line: int, bucket: str, prefix: str, include_done: bool = False) -> list[LifecycleItem]:
    items: list[LifecycleItem] = []
    allowed_states = (" ", "/", "x", "X", "-") if include_done else (" ", "/")
    seq = 1
    i = start_line
    while i < end_line:
        ln = lines[i]
        tm = TASK_STATE_RE.match(ln)
        if tm and not ln.startswith(("\t", "  ")) and tm.group(2) in allowed_states:
            title = strip_canonical_title(tm.group(3))
            sub_notes: list[str] = []
            j = i + 1
            while j < end_line:
                nxt = lines[j]
                if not nxt.strip():
                    break
                if nxt.startswith(("\t", "  ")):
                    sn = nxt.strip().lstrip("-*•– ").strip()
                    if sn:
                        sub_notes.append(sn)
                    j += 1
                    continue
                break
            if title:
                items.append(LifecycleItem(f"{prefix}{seq}", bucket, i, j - 1, title, sub_notes))
                seq += 1
            i = j
            continue
        i += 1
    return items


def _locate_section_line_range(lines: list[str], heading_re: re.Pattern) -> tuple[int, int] | None:
    text = "\n".join(lines) + "\n"
    sec = find_outside_fences(text, heading_re)
    if not sec:
        return None
    _, h_end, m = sec
    s_end = find_section_end(text, h_end, len(m.group("hashes")))
    start_ln = text[:h_end].count("\n") + 1
    end_ln = text[:s_end].count("\n")
    return start_ln, min(end_ln, len(lines))


def _dedup_items_list(items: list[LifecycleItem], prefix: str) -> list[LifecycleItem]:
    from bricks.dedup_core import is_garbage_task_line
    kept: list[LifecycleItem] = []
    seen_keys: dict[str, int] = {}
    for it in items:
        clean_title = strip_canonical_title(it.title)
        if is_garbage_task_line(clean_title):
            continue
        ck = canonical_key(clean_title)
        if not ck:
            continue
        match_idx = seen_keys.get(ck)
        if match_idx is None:
            for idx, prev in enumerate(kept):
                if is_same_lifecycle_item(clean_title, prev.title):
                    match_idx = idx
                    break
        if match_idx is None:
            dedup_subs: list[str] = []
            sub_seen: set[str] = set()
            for sn in it.sub_notes:
                sk = norm_dedup_key(sn)
                if sk and sk not in sub_seen:
                    sub_seen.add(sk)
                    dedup_subs.append(sn)
            seen_keys[ck] = len(kept)
            kept.append(LifecycleItem(f"{prefix}{len(kept) + 1}", it.bucket, it.line_idx, it.end_idx, clean_title, dedup_subs))
        else:
            prev_it = kept[match_idx]
            sub_seen = {norm_dedup_key(x) for x in prev_it.sub_notes}
            for sn in it.sub_notes:
                sk = norm_dedup_key(sn)
                if sk and sk not in sub_seen:
                    sub_seen.add(sk)
                    prev_it.sub_notes.append(sn)
    for it in kept:
        rich = [s for s in it.sub_notes if not s.lower().startswith(("последние действия совершались", "добавлено вручную"))]
        if rich:
            it.sub_notes = rich
        elif len(it.sub_notes) > 1:
            it.sub_notes = it.sub_notes[-1:]
    return kept[:MAX_MIRROR_ITEMS]


def deduplicate_registry(cfg: Config, vindex: FullVaultIndex | None = None) -> dict:
    path = get_registry_path(cfg, vindex)
    if not path.exists():
        return {"changed": False, "control_before": 0, "control_after": 0, "paused_before": 0, "paused_after": 0}

    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = raw.splitlines()
    c_rng = _locate_section_line_range(lines, CONTROL_SEC_RE)
    p_rng = _locate_section_line_range(lines, PAUSED_SEC_RE)
    d_rng = _locate_section_line_range(lines, DONE_SEC_RE)

    c_raw = _parse_bucket(lines, c_rng[0], c_rng[1], "control", "C") if c_rng else []
    p_raw = _parse_bucket(lines, p_rng[0], p_rng[1], "paused", "P") if p_rng else []
    d_raw = _parse_bucket(lines, d_rng[0], d_rng[1], "done", "X", include_done=True) if d_rng else []

    c_clean = _dedup_items_list(c_raw, "C")
    p_clean = _dedup_items_list(p_raw, "P")
    d_clean = _dedup_items_list(d_raw, "X")

    def render_bucket(items: list[LifecycleItem], state_char: str, badge: str) -> list[str]:
        out: list[str] = []
        for it in items:
            out.append(f"- [{state_char}] {badge}{it.title}")
            for sn in it.sub_notes:
                out.append(f"\t- {sn}")
        return out

    rebuilt_parts = [
        "---",
        "tags:",
        "  - control-tasks",
        "  - lego-system",
        "---",
        "🧭 [[Цели на 55 лет]] -> [[Контроль]]",
        "",
        "## 🟥 К Контроль",
    ]
    rebuilt_parts.extend(render_bucket(c_clean, "/", "🟥 К "))
    rebuilt_parts.extend(["", "## ⏸️ Отложенные задачи"])
    rebuilt_parts.extend(render_bucket(p_clean, "/", "⏸️ "))
    rebuilt_parts.extend(["", "## ✅ Снято с контроля и завершено"])
    rebuilt_parts.extend(render_bucket(d_clean, "x", ""))

    new_text = "\n".join(rebuilt_parts).rstrip() + "\n"
    changed = new_text != raw
    if changed:
        backup_file(path, tag="dedup_registry")
        from lego_core import ensure_clickable_dates_in_md; atomic_write_text(path, ensure_clickable_dates_in_md(new_text))
        log.info(
            "Реестр %s очищен от дублей: контроль %d -> %d, отложенные %d -> %d",
            path.name, len(c_raw), len(c_clean), len(p_raw), len(p_clean),
        )
    return {
        "changed": changed,
        "path": str(path),
        "control_before": len(c_raw),
        "control_after": len(c_clean),
        "paused_before": len(p_raw),
        "paused_after": len(p_clean),
        "done_after": len(d_clean),
    }


def load_control_and_paused(cfg: Config, vindex: FullVaultIndex | None = None) -> tuple[list[LifecycleItem], list[LifecycleItem]]:
    path = get_registry_path(cfg, vindex)
    if not path.exists():
        return [], []
    lines = path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    c_rng = _locate_section_line_range(lines, CONTROL_SEC_RE)
    p_rng = _locate_section_line_range(lines, PAUSED_SEC_RE)
    c_items = _dedup_items_list(_parse_bucket(lines, c_rng[0], c_rng[1], "control", "C") if c_rng else [], "C")
    p_items = _dedup_items_list(_parse_bucket(lines, p_rng[0], p_rng[1], "paused", "P") if p_rng else [], "P")
    return c_items, p_items


def _all_existing_registry_titles(lines: list[str], include_done: bool = True) -> list[str]:
    titles: list[str] = []
    for h_re, inc_d in ((CONTROL_SEC_RE, False), (PAUSED_SEC_RE, False), (DONE_SEC_RE, True)):
        if inc_d and not include_done:
            continue
        rng = _locate_section_line_range(lines, h_re)
        if not rng:
            continue
        for it in _parse_bucket(lines, rng[0], rng[1], "any", "A", include_done=inc_d):
            titles.append(it.title)
    return titles


def _insert_entry_into_registry(
    path: Path,
    bucket: str,
    title: str,
    sub_line: str = "",
    check_done_archive: bool = False,
) -> bool:
    from bricks.dedup_core import is_garbage_task_line
    clean_title = strip_canonical_title(title)
    t_key = canonical_key(clean_title)
    if not t_key or len(clean_title) < 4 or is_garbage_task_line(title) or is_garbage_task_line(clean_title):
        return False

    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = raw.splitlines()
    heading_re = CONTROL_SEC_RE if bucket == "control" else PAUSED_SEC_RE
    rng = _locate_section_line_range(lines, heading_re)
    if rng is None:
        heading = "## 🟥 К Контроль" if bucket == "control" else "## ⏸️ Отложенные задачи"
        lines.extend(["", heading])
        rng = (len(lines), len(lines))

    # Проверка дублей строго по каноническому названию (с учетом [/], значков и смыслового перекрытия)
    existing_titles = _all_existing_registry_titles(lines, include_done=check_done_archive)
    for ex in existing_titles:
        if is_same_lifecycle_item(clean_title, ex):
            return False

    badge = "🟥 К " if bucket == "control" else "⏸️ "
    new_block = [f"- [/] {badge}{clean_title}"]
    if sub_line.strip():
        new_block.append(f"\t- {sub_line.strip()}")

    ins_pos = rng[1]
    while ins_pos > rng[0] and not lines[ins_pos - 1].strip():
        ins_pos -= 1
    lines[ins_pos:ins_pos] = new_block
    backup_file(path, tag="lifecycle")
    atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
    return True


def ingest_manual_day_control_paused(cfg: Config, vindex: FullVaultIndex, day: date, note_text: str) -> int:
    """Подхватывает ТОЛЬКО новые пункты, вписанные владельцем руками в карточку дня. Системное зеркало не перезахватывается."""
    if not note_text.strip():
        return 0
    reg_path = ensure_control_registry(cfg, vindex)
    day_str = day.strftime(cfg.date_format)
    added = 0
    for bucket, h_re in (("control", CONTROL_SEC_RE), ("paused", PAUSED_SEC_RE)):
        sec = find_outside_fences(note_text, h_re)
        if not sec:
            continue
        _, h_end, m = sec
        s_end = find_section_end(note_text, h_end, len(m.group("hashes")))
        body = note_text[h_end:s_end]
        in_fence = False
        for raw_line in body.splitlines():
            if raw_line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or raw_line.lstrip().startswith("Завтра [["):
                continue
            s = raw_line.strip()
            if not s or raw_line.startswith(("\t", "  ")) or s.startswith("---"):
                continue
            if re.match(r"^[-*]\s+\[[xX-]\]", s):
                continue
            # Строки, уже отрисованные системным зеркалом, никогда не перезахватываются обратно в реестр
            if SYSTEM_MIRROR_MARKER_RE.search(s):
                continue
            clean = strip_canonical_title(s)
            if len(clean) < 5:
                continue
            sub = f"добавлено вручную [[{day_str}]]"
            if _insert_entry_into_registry(reg_path, bucket, clean, sub_line=sub, check_done_archive=True):
                added += 1
    if added:
        log.info("Из карточки дня %s перенесено %d новых ручных пунктов в реестр Контроль/Отложенные.", day_str, added)
    return added


def format_lifecycle_for_prompt(control_items: list[LifecycleItem], paused_items: list[LifecycleItem]) -> str:
    lines = [
        "### Контур «На контроле» (C) и «Отложенные задачи / пауза» (P) - для голосовых команд lifecycle_updates:",
        "Используй lifecycle_updates, если автор сообщил о ходе/причине задержки задачи (action='progress' -> статус [/]), "
        "поставил задачу на контроль (action='put_on_control'), снял с контроля (action='remove_from_control' - СТРОГО ТОЛЬКО при прямой команде оператора 'сними с контроля / убери с контроля' с explicit_operator_command=True и точной цитатой в operator_command_quote; если дело просто выполнено без команды снятия - используй ТОЛЬКО action='progress'), "
        "отложил на паузу (action='pause' + condition), вернул с паузы в план (action='resume' + target_date/due_time) "
        "или уточнил условие возобновления (action='set_condition').",
    ]
    if control_items:
        lines.append("Текущие задачи на контроле (🟥 К):")
        for it in control_items:
            tail = f" | {it.sub_notes[-1]}" if it.sub_notes else ""
            lines.append(f"- {it.item_id}: {it.title[:130]}{tail[:90]}")
    else:
        lines.append("Текущие задачи на контроле (🟥 К): список пуст")
    if paused_items:
        lines.append("Текущие отложенные задачи (⏸️):")
        for it in paused_items:
            tail = f" | {it.sub_notes[-1]}" if it.sub_notes else ""
            lines.append(f"- {it.item_id}: {it.title[:130]}{tail[:90]}")
    else:
        lines.append("Текущие отложенные задачи (⏸️): список пуст")
    return "\n".join(lines)


def format_control_and_paused_for_day(
    control_items: list[LifecycleItem],
    paused_items: list[LifecycleItem],
) -> tuple[list[str], list[str]]:
    def fmt(items: list[LifecycleItem], badge: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for it in items[:MAX_MIRROR_ITEMS]:
            clean_t = strip_canonical_title(it.title)
            ck = canonical_key(clean_t)
            if not ck or ck in seen:
                continue
            seen.add(ck)
            note_tail = f" *({it.sub_notes[-1]})*" if it.sub_notes else ""
            out.append(f"{badge}{clean_t}{note_tail}")
        return out

    return fmt(control_items, "🟥 К "), fmt(paused_items, "⏸️ ")


def _polish_lc(text: str, vindex: FullVaultIndex, proper_nouns: set[str] | None, linker=None) -> str:
    cleaned = clean_typography(text)
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)


def _append_subnote_to_file(file_path: Path, line_idx: int, sub_line: str, mark_in_progress: bool = True) -> bool:
    if not file_path.exists():
        return False
    lines = file_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    if not (0 <= line_idx < len(lines)):
        return False
    m = TASK_STATE_RE.match(lines[line_idx])
    if not m:
        return False
    if mark_in_progress and m.group(2) == " ":
        lines[line_idx] = f"{m.group(1)}[/]{m.group(3)}"
    ins = line_idx + 1
    while ins < len(lines) and lines[ins].startswith(("\t", "  ")):
        if norm_dedup_key(lines[ins]) == norm_dedup_key(sub_line):
            return False
        ins += 1
    lines.insert(ins, f"\t- {sub_line}")
    backup_file(file_path, tag="progress")
    atomic_write_text(file_path, "\n".join(lines).rstrip() + "\n")
    return True


def _archive_registry_item(reg_path: Path, item: LifecycleItem, done_suffix: str) -> None:
    lines = reg_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    if not (0 <= item.line_idx < len(lines)):
        return
    block = lines[item.line_idx : item.end_idx + 1]
    del lines[item.line_idx : item.end_idx + 1]

    done_rng = _locate_section_line_range(lines, DONE_SEC_RE)
    if done_rng is None:
        lines.extend(["", "## ✅ Снято с контроля и завершено"])
        done_rng = (len(lines), len(lines))

    first = re.sub(r"^(\s*[-*]\s+)\[[^\]]\]", r"\1[x]", block[0])
    archived = [f"{first} *({done_suffix})*"] + block[1:]
    lines[done_rng[1] : done_rng[1]] = archived
    backup_file(reg_path, tag="lifecycle_done")
    atomic_write_text(reg_path, "\n".join(lines).rstrip() + "\n")


def apply_lifecycle_updates(
    cfg: Config,
    vindex: FullVaultIndex,
    day: date,
    open_candidates: list,
    actions: list[TaskLifecycleAction],
    linker=None,
    proper_nouns: set[str] | None = None,
    operator_text: str = "",
) -> list[str]:
    if not actions:
        return []
    reg_path = ensure_control_registry(cfg, vindex)
    day_str = day.strftime(cfg.date_format)
    cand_map = {c.item_id.upper(): c for c in (open_candidates or [])}
    summary: list[str] = []

    for act in actions:
        c_items, p_items = load_control_and_paused(cfg, vindex)
        reg_map = {it.item_id.upper(): it for it in (c_items + p_items)}
        iid = (act.item_id or "").strip().upper()
        note_clean = _polish_lc(act.note, vindex, proper_nouns, linker) if act.note else ""
        cond_clean = _polish_lc(act.condition, vindex, proper_nouns, linker) if act.condition else ""
        title_clean = _polish_lc(act.title, vindex, proper_nouns, linker) if act.title else ""
        sp_clean = vindex.reconcile_wikilinks(clean_typography(act.sphere)).strip().rstrip(":") if act.sphere else ""
        if sp_clean.lower() == "[[машин]]":
            sp_clean = "[[машин|Машина]]"
        full_title = (
            f"{sp_clean}: {lowercase_leading_word(title_clean, proper_nouns)}"
            if (sp_clean and title_clean and not title_clean.lower().startswith(sp_clean.lower()))
            else title_clean
        )

        if act.action == "progress":
            prefix_lbl = "причина" if act.is_blocker else "ход"
            sub_txt = f"{prefix_lbl} ([[{day_str}]]): {note_clean or cond_clean}"
            if not (note_clean or cond_clean):
                continue
            if iid in reg_map:
                it = reg_map[iid]
                if _append_subnote_to_file(reg_path, it.line_idx, sub_txt, mark_in_progress=True):
                    summary.append(f"[/] {it.title}: {sub_txt}")
            elif iid in cand_map and cand_map[iid].file_path:
                cand = cand_map[iid]
                if _append_subnote_to_file(cand.file_path, cand.line_idx, sub_txt, mark_in_progress=True):
                    summary.append(f"[/] {cand.text}: {sub_txt}")

        elif act.action == "put_on_control":
            tgt_title = full_title
            if not tgt_title and iid in cand_map:
                tgt_title = cand_map[iid].text
            elif not tgt_title and iid in reg_map:
                tgt_title = reg_map[iid].title
            if not tgt_title:
                continue
            sub = f"поставлено на контроль [[{day_str}]]" if not (note_clean or cond_clean) else f"ход ([[{day_str}]]): {note_clean or cond_clean}"
            if _insert_entry_into_registry(reg_path, "control", tgt_title, sub_line=sub, check_done_archive=False):
                summary.append(f"🟥 К поставлено на контроль: {strip_canonical_title(tgt_title)}")
            if iid in cand_map and cand_map[iid].file_path:
                _append_subnote_to_file(cand_map[iid].file_path, cand_map[iid].line_idx, f"поставлено на контроль ([[{day_str}]])", mark_in_progress=True)
            if iid in reg_map and reg_map[iid].bucket == "paused":
                _archive_registry_item(reg_path, reg_map[iid], f"переведено на контроль [[{day_str}]]")

        elif act.action == "remove_from_control":
            if iid in reg_map and reg_map[iid].bucket == "control":
                it = reg_map[iid]
                _exp_cmd = bool(getattr(act, "explicit_operator_command", False))
                _quote = str(getattr(act, "operator_command_quote", "") or "").strip()
                _has_phrase = bool(CONTROL_REMOVE_CMD_RE.search(_quote)) and len(_quote) >= 10
                if operator_text.strip():
                    _has_phrase = _has_phrase and bool(CONTROL_REMOVE_CMD_RE.search(operator_text))
                if not (_exp_cmd and _has_phrase):
                    _hold_note = f"ход ([[{day_str}]]): {note_clean or 'получено обновление'} (ожидает прямой команды оператора на снятие с контроля)"
                    _append_subnote_to_file(reg_path, it.line_idx, _hold_note, mark_in_progress=True)
                    summary.append(f"🟥 К оставлено на контроле (нужна команда оператора): {it.title}")
                    log.warning("[CONTROL_GUARD] Заблокировано автоснятие с контроля без прямой команды оператора: %s (exp=%s, quote=%r)", it.title[:80], _exp_cmd, _quote[:80])
                    continue
                _archive_registry_item(reg_path, it, f"снято с контроля по команде оператора [[{day_str}]]" + (f": {note_clean}" if note_clean else ""))
                summary.append(f"снято с контроля (команда оператора): {it.title}")
                t_dt = parse_note_date(act.target_date.strip(), cfg.date_format) if act.target_date else None
                if t_dt:
                    tm_m = DUE_TIME_RE.match((act.due_time or "").strip())
                    tm_pref = f"⏰ {int(tm_m.group(1)):02d}:{tm_m.group(2)} " if tm_m else ""
                    insert_priority_tasks(cfg, cfg.daily_dir / f"{t_dt.strftime(cfg.date_format)}.md", t_dt, [f"- [ ] {tm_pref}{it.title}"], source_day_str=day_str)
                    summary.append(f"назначено в план {t_dt.strftime(cfg.date_format)}: {tm_pref}{it.title}")

        elif act.action == "pause":
            tgt_title = full_title
            if not tgt_title and iid in cand_map:
                tgt_title = cand_map[iid].text
            elif not tgt_title and iid in reg_map:
                tgt_title = reg_map[iid].title
            if not tgt_title:
                continue
            sub = f"условие ([[{day_str}]]): {cond_clean or note_clean or 'отложено до готовности условий'}"
            if _insert_entry_into_registry(reg_path, "paused", tgt_title, sub_line=sub, check_done_archive=False):
                summary.append(f"⏸️ переведено в отложенные: {strip_canonical_title(tgt_title)}")
            if iid in cand_map and cand_map[iid].file_path:
                _append_subnote_to_file(cand_map[iid].file_path, cand_map[iid].line_idx, f"отложено на паузу ([[{day_str}]])", mark_in_progress=True)

        elif act.action == "resume":
            if iid in reg_map and reg_map[iid].bucket == "paused":
                it = reg_map[iid]
                t_dt = parse_note_date(act.target_date.strip(), cfg.date_format) if act.target_date else (day + timedelta(days=1))
                if t_dt is None:
                    t_dt = day + timedelta(days=1)
                t_str = t_dt.strftime(cfg.date_format)
                tm_m = DUE_TIME_RE.match((act.due_time or "").strip())
                tm_pref = f"⏰ {int(tm_m.group(1)):02d}:{tm_m.group(2)} " if tm_m else ""
                insert_priority_tasks(cfg, cfg.daily_dir / f"{t_str}.md", t_dt, [f"- [ ] {tm_pref}{it.title}"], source_day_str=day_str)
                _archive_registry_item(reg_path, it, f"снято с паузы в работу на [[{t_str}]]")
                summary.append(f"▶️ снято с паузы на {t_str}: {tm_pref}{it.title}")

        elif act.action == "set_condition":
            if iid in reg_map and (cond_clean or note_clean):
                it = reg_map[iid]
                sub_txt = f"условие ([[{day_str}]]): {cond_clean or note_clean}"
                if _append_subnote_to_file(reg_path, it.line_idx, sub_txt, mark_in_progress=False):
                    summary.append(f"обновлено условие [{it.title}]: {cond_clean or note_clean}")

    return summary

def remove_control_by_operator_command(cfg: Config, vindex: FullVaultIndex, query: str, day: date | None = None) -> tuple[bool, str]:
    """Прямая команда оператора (/uncontrol C1 | часть названия) для немедленного снятия дела с контроля (0 запросов Gemini)."""
    q = (query or '').strip()
    if not q:
        return False, "Укажите ID (например C1) или ключевые слова задачи на контроле."
    reg_path = ensure_control_registry(cfg, vindex)
    c_items, _ = load_control_and_paused(cfg, vindex)
    target = None
    q_up = q.upper()
    for it in c_items:
        if it.item_id.upper() == q_up:
            target = it
            break
    if target is None:
        q_low = q.lower()
        matches = [it for it in c_items if q_low in it.title.lower()]
        if len(matches) == 1:
            target = matches[0]
        elif len(matches) > 1:
            opts = "\n".join(f"– {it.item_id}: {it.title[:90]}" for it in matches)
            return False, f"Найдено несколько задач на контроле, уточните ID (/uncontrol C...):\n{opts}"
    if target is None:
        return False, f"Задача '{q}' не найдена в активном списке 🟥 К Контроль."
    eff_d = day or date.today()
    d_str = eff_d.strftime(cfg.date_format)
    _archive_registry_item(reg_path, target, f"снято с контроля по команде оператора [[{d_str}]]")
    return True, f"✅ Снято с контроля ({target.item_id}): {target.title}"


def sync_uncompleted_to_paused(cfg: Config, vindex: FullVaultIndex, ref_day: date | None = None, lookback_days: int = 7, dry_run: bool = False) -> list[str]:
    """Автоматически переносит невыполненные верхнеуровневые дела прошлых дней (нет галочки [x], нет [/]/[-],
    нет корректировок оператора и задача не перенесена в будущие дни/недельный план) в ## ⏸️ Отложенные задачи."""
    today = ref_day or date.today()
    reg_path = ensure_control_registry(cfg, vindex)
    if not dry_run:
        deduplicate_registry(cfg, vindex)

    resolved_or_active_titles: list[str] = []
    for delta in range(-7, lookback_days + 2):
        d = today - timedelta(days=delta)
        dp = cfg.daily_dir / f"{d.strftime(cfg.date_format)}.md"
        if not dp.exists():
            continue
        for ln in dp.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            tm = TASK_STATE_RE.match(ln)
            if not tm or ln.startswith(('\t', '  ')):
                continue
            st_ch = tm.group(2)
            if d >= today or st_ch in ('x', 'X', '/', '-'):
                t_clean = strip_canonical_title(tm.group(3))
                if t_clean:
                    resolved_or_active_titles.append(t_clean)

    mon_cur = today - timedelta(days=today.weekday())
    for mon in (mon_cur, mon_cur - timedelta(days=7)):
        w_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
        wp = (vindex.find_note(w_name) if vindex else None) or (cfg.goals_dir / f"{w_name}.md")
        if wp and wp.exists():
            for ln in wp.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                tm = TASK_STATE_RE.match(ln)
                if tm and not ln.startswith(('\t', '  ')) and tm.group(2) in ('x', 'X', '/', '-'):
                    t_clean = strip_canonical_title(tm.group(3))
                    if t_clean:
                        resolved_or_active_titles.append(t_clean)

    reg_lines = reg_path.read_text(encoding='utf-8-sig', errors='ignore').splitlines()
    existing_reg = _all_existing_registry_titles(reg_lines, include_done=True)
    added_titles: list[str] = []

    for delta in range(1, max(1, int(lookback_days)) + 1):
        d = today - timedelta(days=delta)
        d_str = d.strftime(cfg.date_format)
        dp = cfg.daily_dir / f"{d_str}.md"
        if not dp.exists():
            continue
        raw_d = dp.read_text(encoding="utf-8-sig", errors="ignore")
        psec = find_outside_fences(raw_d, PRIORITY_SEC_HDR_RE)
        if not psec:
            continue
        _, h_end, m_h = psec
        s_end = find_section_end(raw_d, h_end, len(m_h.group("hashes")))
        sec_lines = raw_d[h_end:s_end].splitlines()
        i = 0
        while i < len(sec_lines):
            ln = sec_lines[i]
            tm = TASK_STATE_RE.match(ln)
            if not tm or ln.startswith(('\t', '  ')) or tm.group(2) != ' ':
                i += 1
                continue
            has_operator_adj = bool(INLINE_OPERATOR_ADJ_RE.search(tm.group(3))) or bool(EPHEMERAL_PAST_TASK_RE.search(tm.group(3)))
            j = i + 1
            while j < len(sec_lines) and (sec_lines[j].startswith(('\t', '  ')) or not sec_lines[j].strip()):
                if OPERATOR_ADJ_SUB_RE.search(sec_lines[j]):
                    has_operator_adj = True
                j += 1
            title_raw = strip_canonical_title(tm.group(3))
            i = j
            if has_operator_adj or len(title_raw) < 6:
                continue
            _matched_any = any(is_same_lifecycle_item(title_raw, ex) for ex in (existing_reg + resolved_or_active_titles + added_titles))
            if _matched_any:
                continue
            sub = f"не выполнено [[{d_str}]] (без отметки и корректировок)"
            if dry_run:
                added_titles.append(f"{title_raw} [{sub}]")
            else:
                if _insert_entry_into_registry(reg_path, "paused", title_raw, sub_line=sub, check_done_archive=True):
                    added_titles.append(title_raw)
                    existing_reg.append(title_raw)
    if added_titles and not dry_run:
        log.info("[AUTO_PAUSED] Перенесено невыполненных дел прошлых дней в Отложенные: %d", len(added_titles))
    if not dry_run:
        try:
            from bricks.ikigai_task_governor import audit_and_clean_paused_registry
            audit_and_clean_paused_registry(cfg, vindex, ref_day=ref_day)
        except Exception:
            pass
    return added_titles

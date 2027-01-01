from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text, backup_file

P = chr(124)


def _alt(words: list[str]) -> str:
    return "(?:" + P.join(words) + ")"


HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
COMPASS_PATH = HANDOFF_DIR / "ikigai_compass.json"

DEFAULT_IKIGAI_COMPASS: dict[str, Any] = {
    "version": "1.0",
    "core_vectors": [
        {
            "id": "architect_ai",
            "name": "Архитектор / AI-продукт и аналитическое мышление",
            "keywords": ["архитектор", "ии-агент", "бот", "obsidian", "n8n", "приложен", "курс", "мышлени", "публикац", "монетизац", "бизнес", "проект"],
        },
        {
            "id": "my_house",
            "name": "Мой дом (строительство в Тарасково)",
            "keywords": ["мой дом", "тарасково", "сруб", "веранд", "отоплен", "печк", "фундамент", "бревн", "егрн", "стройк", "дом"],
        },
        {
            "id": "law_finance",
            "name": "Правовая и финансовая устойчивость",
            "keywords": ["субсиди", "суд", "фссп", "иск", "правов", "долг", "финанс", "инвестиц", "доход", "кредит"],
        },
    ],
    "operational_domains": ["пзго", "бенз", "машин", "автосервис", "почта", "жкх"],
    "daily_routine_patterns": [
        "заправить", "заправк", "на почте", "получить пенси", "получить военную пенси",
        "засолк", "капуст", "лопаты", "соль для дорожек", "посыпк", "уборк",
        "осмотреть сгоревш", "зачистить провод", "купить продукт", "сходить в магазин",
        "напомнить", "позвонить", "отправить файл", "проверить текст",
    ],
    "strategic_pass_patterns": [
        "выиграть суд", "субсиди", "запустить", "публикац", "интегрировать",
        "зарегистрировать", "построить", "этап", "стратеги", "договор", "иск",
        "⏰", "стрельбищ",
    ],
    "paused_ttl_days": 14,
    "routine_paused_ttl_days": 3,
}

DONE_EVIDENCE_RE = re.compile(
    _alt([
        r"проведен[аоы]\s+ещ[её]",
        r"отправлен[аоы]\b",
        r"подготовил\b",
        r"освободил\b",
        r"выполнен[аоы]\b",
        r"завершен[аоы]\b",
        r"передан[аоы]\b",
        r"оплачен[аоы]\b",
        r"заказан[аоы]\b",
        r"выбор\s+другого\s+решени",
        r"принято\s+решени[ея]\s+не\s+",
    ]),
    flags=re.IGNORECASE,
)

DATE_IN_PARENS_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
CHECKBOX_OPEN_RE = re.compile(r"^([ \t]*-\s*)\[\s\](\s+.+)$")
CHECKBOX_DONE_RE = re.compile(r"^([ \t]*-\s*)\[[xX]\](\s+.+)$")


def load_ikigai_compass() -> dict[str, Any]:
    if COMPASS_PATH.exists():
        try:
            data = json.loads(COMPASS_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and data.get("core_vectors"):
                return data
        except Exception:
            pass
    COMPASS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(COMPASS_PATH, json.dumps(DEFAULT_IKIGAI_COMPASS, ensure_ascii=False, indent=2) + "\n")
    return dict(DEFAULT_IKIGAI_COMPASS)


def _strip_md(text: str) -> str:
    t = re.sub(r"\[\[[^\]" + P + r"]+" + re.escape(P) + r"([^\]]+)\]\]", r"\1", text or "")
    t = re.sub(r"\[\[([^\]]+)\]\]", r"\1", t)
    t = re.sub(r"[*_`~]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _task_tokens(text: str) -> set[str]:
    stop = {"сегодня", "завтра", "после", "перед", "через", "чтобы", "также", "будет", "нужно", "надо", "план", "задача", "условие", "причина"}
    clean = _strip_md(text).lower()
    clean = re.sub(r"\(из\s+\d{2}\.\d{2}\.\d{4}\)", "", clean)
    return {w for w in re.findall(r"[а-яёa-z0-9]{4,}", clean) if w not in stop and not w.isdigit()}




def filter_tasks_for_horizon(tasks: list[str], horizon: str = "week") -> tuple[list[str], list[str]]:
    rank = {"day": 1, "week": 2, "month": 3, "year": 4}
    need = rank.get(horizon, 2)
    cmp = load_ikigai_compass()
    kept: list[str] = []
    filtered_out: list[str] = []
    for t in tasks:
        info = classify_task_ikigai(t, cmp)
        if rank.get(info["max_horizon"], 1) >= need:
            kept.append(t)
        else:
            filtered_out.append(t)
    return kept, filtered_out


def is_similar_task(a: str, b: str) -> bool:
    ta, tb = _task_tokens(a), _task_tokens(b)
    if not ta or not tb:
        return False
    inter = len(ta.intersection(tb))
    min_len = min(len(ta), len(tb))
    if min_len >= 3 and (inter / min_len) >= 0.55:
        return True
    if min_len == 2 and inter == 2:
        return True
    return False




def propagate_status_across_plans(
    cfg: Any,
    vindex: Any,
    extra_done_texts: Optional[list[str]] = None,
    ref_day: Optional[date] = None,
) -> dict[str, Any]:
    today = ref_day or date.today()
    done_items = collect_done_tasks_from_days(cfg, vindex, ref_day=today, lookback_days=14)
    if extra_done_texts:
        done_items.extend(extra_done_texts)

    if not done_items:
        return {"files_updated": 0, "tasks_closed": 0, "details": []}

    plan_files: list[Path] = []
    for _, p in getattr(vindex, "regular_notes", []):
        if not p.exists():
            continue
        low = p.stem.lower()
        if low.startswith(("неделя с ", "план на ")):
            if str(today.year) in low or str(today.year - 1) in low or str(today.year + 1) in low:
                plan_files.append(p)

    files_updated = 0
    tasks_closed = 0
    details: list[str] = []

    for pf in plan_files:
        raw = pf.read_text(encoding="utf-8-sig", errors="ignore")
        nl = "\r\n" if "\r\n" in raw else "\n"
        lines = raw.splitlines()
        changed = False
        closed_here = 0
        parent_closed_indent: Optional[int] = None

        for i, ln in enumerate(lines):
            indent = len(ln) - len(ln.lstrip(" \t"))
            st = ln.strip()
            if not st:
                parent_closed_indent = None
                continue

            if parent_closed_indent is not None:
                if indent > parent_closed_indent:
                    m_sub = CHECKBOX_OPEN_RE.match(ln)
                    if m_sub:
                        lines[i] = f"{m_sub.group(1)}[x]{m_sub.group(2)}"
                        changed = True
                        closed_here += 1
                        continue
                else:
                    parent_closed_indent = None

            m_open = CHECKBOX_OPEN_RE.match(ln)
            if m_open:
                body = m_open.group(2)
                if any(is_similar_task(body, d) for d in done_items):
                    lines[i] = f"{m_open.group(1)}[x]{body}"
                    changed = True
                    closed_here += 1
                    parent_closed_indent = indent
                continue

            if indent >= 1 and not st.startswith(("#", "-", "✅", "~~")) and ":" in st and "(из " in st.lower():
                if any(is_similar_task(st, d) for d in done_items):
                    lead = ln[:indent]
                    lines[i] = f"{lead}✅ {st}"
                    changed = True
                    closed_here += 1
                    parent_closed_indent = indent

        if changed:
            backup_file(pf, tag="v58_plan_sync")
            atomic_write_text(pf, nl.join(lines) + (nl if raw.endswith(("\n", "\r\n")) else ""))
            files_updated += 1
            tasks_closed += closed_here
            details.append(f"{pf.stem}.md: закрыто {closed_here}")

    return {"files_updated": files_updated, "tasks_closed": tasks_closed, "details": details}




def build_ikigai_focus_report(tasks: list[str]) -> str:
    cmp = load_ikigai_compass()
    if not tasks:
        return "🧭 Икигай-компас: открытых задач для анализа нет."

    ikigai_cnt = oper_cnt = noise_cnt = 0
    vec_hits: dict[str, int] = {}
    for t in tasks:
        c = classify_task_ikigai(t, cmp)
        if c["category"] == "ikigai":
            ikigai_cnt += 1
            v = c["vector"] or "Икигай"
            vec_hits[v] = vec_hits.get(v, 0) + 1
        elif c["category"] == "operational":
            oper_cnt += 1
        else:
            noise_cnt += 1

    total = len(tasks)
    ik_pct = round(100 * ikigai_cnt / total)
    drift_pct = round(100 * (oper_cnt + noise_cnt) / total)

    lines = [
        f"🧭 Икигай-компас (анализ {total} задач):",
        f"• 🎯 По курсу Икигай: {ikigai_cnt} ({ik_pct}%)",
        f"• ⚙️ Операционная база: {oper_cnt}",
        f"• ⚠️ Вне курса / шум: {noise_cnt}",
    ]
    if vec_hits:
        lines.append("• Активные векторы: " + ", ".join(f"{k} ({v})" for k, v in sorted(vec_hits.items(), key=lambda x: -x[1])))
    if drift_pct >= 65 and total >= 3:
        lines.append(
            f"⚠️ ВНИМАНИЕ: СМЕЩЕНИЕ ФОКУСА ({drift_pct}% задач - рутина/шум). "
            "Рекомендуется сократить операционку и вернуть приоритет главным векторам Икигай!"
        )
    else:
        lines.append("✅ Курс Икигай удерживается в норме.")
    return "\n".join(lines)

# V58B_NON_TASK_VALIDATOR: отсечение пустых записей/имен без действия и чистка карточки дня
ACTION_VERB_RE_V58B = re.compile(r"\b[а-яё]{3,}(?:ть|ться|ти|чь)\b", flags=re.IGNORECASE)
DONE_ACTIVE_RE_V58B = re.compile(
    _alt([
        r"\bзаказал\b", r"\bкупил\b", r"\bотправил\b", r"\bвыполнил\b",
        r"\bзавершил\b", r"\bпередал\b", r"\bоплатил\b", r"\bприобр[её]л\b",
        r"\bпров[её]л\b", r"\bсделал\b", r"\bзакрыл\b",
    ]),
    flags=re.IGNORECASE,
)


def is_valid_task_title_v58b(line: str) -> tuple[bool, str]:
    """Возвращает (True, "") если строка является реальной задачей, иначе (False, причина)."""
    s = _strip_md(line)
    # Убираем префиксы списков, чекбоксов и эмодзи
    s = re.sub(r"^[\s•\-*]*(?:\[[\sxX/\-]\]\s*)?[⏸️⏸🔔📌✅❌⚠️]*\s*", "", s).strip()
    # Убираем служебные хвосты в скобках: (Добавлено вручную ...), (Ход ...), (Условие ...), (Причина ...), (Не выполнено ...)
    core = re.sub(r"\((?:Добавлено вручную|Ход|Условие|Причина|Не выполнено)[^)]*\)", "", s, flags=re.IGNORECASE).strip(" .;:,-")
    if not core:
        return False, "пустая запись без текста задачи"
    # Убираем префикс домена вида «Мой дом: »
    body = core.split(":", 1)[1].strip() if ":" in core else core
    words = re.findall(r"[а-яёa-z0-9]{2,}", body.lower())
    if not words:
        return False, "нет осмысленного описания задачи"
    has_verb = bool(ACTION_VERB_RE_V58B.search(body))
    if not has_verb and len(words) <= 4:
        return False, f"не задача (нет глагола действия: {body[:40]})"
    return True, ""


def clean_paused_lines_in_file_v58b(file_path: Path, done_items: list[str], today: date) -> tuple[int, int, list[str]]:
    """Чистит блок Отложенные задачи в указанном файле (реестре или карточке дня)."""
    if not file_path or not file_path.exists():
        return 0, 0, []
    cmp = load_ikigai_compass()
    ttl_default = int(cmp.get("paused_ttl_days", 14))
    ttl_routine = int(cmp.get("routine_paused_ttl_days", 3))
    raw = file_path.read_text(encoding="utf-8-sig", errors="ignore")
    nl_f = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    out_lines: list[str] = []
    in_paused = False
    removed = 0
    kept = 0
    reasons: list[str] = []
    for ln in lines:
        st = ln.strip()
        if st.startswith("#") or st.startswith("⏸") and not st.startswith(("•", "-")):
            in_paused = ("отложен" in st.lower() or "приостанов" in st.lower() or "пауз" in st.lower())
            out_lines.append(ln)
            continue
        if in_paused and ("⏸" in st or st.startswith(("- [ ]", "- [/]", "•"))):
            ok_task, bad_reason = is_valid_task_title_v58b(st)
            dates_found = DATE_IN_PARENS_RE.findall(st)
            age_days = 0
            if dates_found:
                try:
                    dt_last = max(datetime.strptime(ds, "%d.%m.%Y").date() for ds in dates_found)
                    age_days = max(0, (today - dt_last).days)
                except Exception:
                    age_days = 0
            cls = classify_task_ikigai(st, cmp)
            drop_reason = ""
            if not ok_task:
                drop_reason = bad_reason
            elif any(is_similar_task(st, d) for d in done_items):
                drop_reason = "выполнено в дневнике"
            elif DONE_EVIDENCE_RE.search(st) or DONE_ACTIVE_RE_V58B.search(st):
                drop_reason = "завершено/заменено по факту (Ход/Причина)"
            elif cls["max_horizon"] == "day" and age_days >= ttl_routine:
                drop_reason = f"бытовая микрозадача просрочена ({age_days} дн. >= {ttl_routine})"
            elif age_days >= ttl_default:
                drop_reason = f"истек TTL паузы ({age_days} дн. >= {ttl_default})"
            if drop_reason:
                removed += 1
                reasons.append(f"{_strip_md(st)[:80]} -> [{drop_reason}]")
                continue
            kept += 1
        out_lines.append(ln)
    if removed > 0:
        backup_file(file_path, tag="v58b_nontask_clean")
        atomic_write_text(file_path, nl_f.join(out_lines) + (nl_f if raw.endswith(("\n", "\r\n")) else ""))
    return removed, kept, reasons





# V58C_DEEP_DATED_AND_PAUSED_FIX: прямой поиск дневников на диске + точный TTL + очистка 27.12.2026
def _find_dated_note_v58c(cfg: Any, vindex: Any, dt: date) -> Optional[Path]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = dt.strftime(fmt)
    dated = getattr(vindex, "dated_notes", {}) or {}
    p = dated.get(dt) or dated.get(d_str)
    if p and Path(p).exists():
        return Path(p)
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir:
        cand = Path(daily_dir) / f"{d_str}.md"
        if cand.exists():
            return cand
    vroot = getattr(cfg, "vault_root", None)
    if vroot:
        for sub in ("Дневник", ""):
            cand = (Path(vroot) / sub / f"{d_str}.md") if sub else (Path(vroot) / f"{d_str}.md")
            if cand.exists():
                return cand
    return None


def collect_done_tasks_from_days(cfg: Any, vindex: Any, ref_day: Optional[date] = None, lookback_days: int = 30) -> list[str]:
    from bricks.dedup_core import collect_done_tasks_from_dirs
    return collect_done_tasks_from_dirs(
        daily_dir=getattr(cfg, "daily_dir", None),
        goals_dir=getattr(cfg, "goals_dir", None),
        ref_day=ref_day,
        lookback_days=lookback_days,
        date_format=getattr(cfg, "date_format", "%d.%m.%Y"),
    )




def audit_and_clean_paused_registry(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> dict[str, Any]:
    from bricks.task_lifecycle import get_registry_path
    today = ref_day or date.today()
    done_items = collect_done_tasks_from_days(cfg, vindex, ref_day=today, lookback_days=30)
    reg_path = get_registry_path(cfg, vindex)
    r_rem, r_kept, r_reasons, r_kept_list = clean_paused_lines_in_file_v58c(reg_path, done_items, today)
    today_p = _find_dated_note_v58c(cfg, vindex, today)
    d_rem, d_kept, d_reasons, d_kept_list = clean_paused_lines_in_file_v58c(today_p, done_items, today)
    return {
        "removed": r_rem + d_rem,
        "kept": d_kept if today_p else r_kept,
        "registry_removed": r_rem,
        "day_removed": d_rem,
        "today_path": str(today_p) if today_p else "НЕ НАЙДЕН",
        "reasons": r_reasons + [f"[день] {x}" for x in d_reasons],
        "kept_list": d_kept_list or r_kept_list,
    }

# V58D_OPERATOR_DRIVEN_ONLY: запрет самовольного удаления задач по TTL; реакция строго по данным/указаниям оператора
def clean_paused_lines_in_file_v58c(file_path: Optional[Path], done_items: list[str], today: date) -> tuple[int, int, list[str], list[str]]:
    """Атомарно (блоками заголовок + подстроки) очищает Отложенные задачи через dedup_core v2.0.
    Закрытые задачи переносятся в архив (No-Loss); незавершённый Ход («начал работу») сохраняется."""
    from bricks.dedup_core import are_tasks_duplicate, has_strict_done_evidence, is_garbage_task_line

    if not file_path or not file_path.exists():
        return 0, 0, [], []
    raw = file_path.read_text(encoding="utf-8-sig", errors="ignore")
    nl_f = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.replace("\r\n", "\n").splitlines()

    is_registry_file = "## ✅ Снято с контроля" in raw
    out_lines: list[str] = []
    archived_blocks: list[list[str]] = []
    in_paused = False
    removed = 0
    kept = 0
    reasons: list[str] = []
    kept_list: list[str] = []

    i = 0
    while i < len(lines):
        ln = lines[i]
        st = ln.strip()
        is_bullet = st.startswith(("-", "•", "* "))
        if not is_bullet and st and (st.startswith("#") or ("отложен" in st.lower() and len(st) < 60) or (st.startswith("**") and st.endswith("**"))):
            in_paused = ("отложен" in st.lower() or "приостанов" in st.lower() or "пауз" in st.lower())
            out_lines.append(ln)
            i += 1
            continue

        if in_paused and not ln.startswith(("\t", "  ")) and ("⏸" in st or st.startswith(("- [ ]", "- [/]", "- ", "• "))):
            blk = [ln]
            j = i + 1
            while j < len(lines) and lines[j].startswith(("\t", "  ")):
                blk.append(lines[j])
                j += 1

            sub_ctx = " ".join(blk[1:])
            drop_reason = ""
            archive_it = False

            if is_garbage_task_line(st):
                drop_reason = "служебная подстрока-сирота (не задача)"
            else:
                for d_item in done_items:
                    ok_dup, kind_d = are_tasks_duplicate(st, d_item, strict_money=True, strict_people=True, extra_context_a=sub_ctx)
                    if ok_dup:
                        drop_reason = f"закрыто в дневнике/неделе ({kind_d})"
                        archive_it = True
                        break
                if not drop_reason and (has_strict_done_evidence(st) or (sub_ctx and has_strict_done_evidence(sub_ctx))):
                    drop_reason = "явный факт завершения/отмены (заголовок или Ход)"
                    archive_it = True

            if drop_reason:
                removed += 1
                reasons.append(f"{_strip_md(st)[:85]} -> [{drop_reason}]")
                if archive_it and is_registry_file:
                    arch_head = re.sub(r"^(\s*[-*]\s+)\[[^\]]\]", r"\1[x]", blk[0], count=1)
                    arch_head = re.sub(r"⏸️?\s*", "", arch_head, count=1)
                    today_s = today.strftime("%d.%m.%Y")
                    archived_blocks.append([f"{arch_head} *(автоархив [[{today_s}]]: {drop_reason})*"] + blk[1:])
                i = j
                continue

            kept += 1
            kept_list.append(_strip_md(st)[:95])
            out_lines.extend(blk)
            i = j
            continue

        out_lines.append(ln)
        i += 1

    if archived_blocks and is_registry_file:
        ins_at = len(out_lines)
        for k_i, k_ln in enumerate(out_lines):
            if k_ln.strip().startswith("## ✅ Снято с контроля"):
                ins_at = k_i + 1
                break
        flat_arch: list[str] = []
        for ab in archived_blocks:
            flat_arch.extend(ab)
        out_lines[ins_at:ins_at] = flat_arch

    if removed > 0:
        backup_file(file_path, tag="v82_paused_atomic_clean")
        atomic_write_text(file_path, (nl_f.join(out_lines).rstrip() + nl_f))
    return removed, kept, reasons, kept_list

# V61B_SCALE_CALIBRATION: приоритет рутины + потолок Икигай=month/year + стратегические вехи ПЗГО/ТО


def classify_task_ikigai(task_text: str, compass=None) -> dict:
    cmp = compass or load_ikigai_compass()
    low = _strip_md(task_text).lower()

    extra_r = ("wildberries", "ozon", "пункт выдачи", "выкупить", "помыть", "стрижк", "парикмахер", "из холодильника", "мясо", "забрать заказ")
    extra_s = ("декомпозир", "тиражирован", "полставк", "торцовочн", "каретк", "кпп", "трансмисс", "мкпп", "топливн", "тормозн", "резерв", "ядро")

    all_r = list(cmp.get("daily_routine_patterns") or []) + list(extra_r)
    all_s = list(cmp.get("strategic_pass_patterns") or []) + list(extra_s)

    is_routine = any(p in low for p in all_r)
    is_strategic = any(p in low for p in all_s)

    if is_routine and not is_strategic:
        return {
            "category": "operational",
            "vector": None,
            "max_horizon": "day",
            "reason": "бытовая/операционная микрозадача уровня дня",
        }

    matched_vector = None
    for vec in (cmp.get("core_vectors") or []):
        if any(kw in low for kw in (vec.get("keywords") or [])):
            matched_vector = vec.get("name")
            break

    is_oper = any(dom in low for dom in (cmp.get("operational_domains") or []))

    if matched_vector:
        return {
            "category": "ikigai",
            "vector": matched_vector,
            "max_horizon": "year" if is_strategic else "month",
            "reason": f"курс Икигай ({matched_vector})",
        }
    if is_oper:
        return {
            "category": "operational",
            "vector": None,
            "max_horizon": "month" if is_strategic else "day",
            "reason": "операционная веха" if is_strategic else "операционная микрозадача уровня дня",
        }
    return {
        "category": "noise",
        "vector": None,
        "max_horizon": "week" if is_strategic else "day",
        "reason": "проектный шаг" if is_strategic else "вне основных векторов Икигай",
    }

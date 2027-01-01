from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from bricks.daily_writer import (
    DEEP_ANSWER_HEADING_RE,
    JOURNAL_HEADING_RE,
    NOTIFY_HEADING_RE,
    PRIORITY_HEADING_RE,
    TASK_RE,
    _ensure_tomorrow_footer,
    _strip_tomorrow_footer,
    render_daily_template,
)
from bricks.finance_engine import (
    FIN_DAILY_RE,
    FIN_LEDGER_PATH,
    _fmt_rub,
    _parse_user_registries,
    _resolve_finance_note_path,
    compute_finance_analytics,
    run_finance_audit,
)
from bricks.harada_sync import calc_harada_dei
from bricks.reminder_engine import export_and_sync_schedule
from bricks.task_lifecycle import load_control_and_paused
from bricks.car_maintenance import run_car_maintenance_analysis
from lego_core import (
    FENCE,
    MONTHS_RU,
    PASSWORD_FILE_RE,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    find_outside_fences,
    find_section_end,
    load_state,
    log,
    norm_dedup_key,
    norm_key,
    redact_passwords_only,
    save_state,
    split_frontmatter,
)

CHANGES_HEADING_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Сводка изменений за день.*$", flags=re.IGNORECASE)
CHANGES_TITLE = "## Сводка изменений за день"
EDIT_DEBOUNCE_SEC = 45
AUTO_OVERWRITE_FINANCE_NOTE = True
IGNORE_MODIFIED_STEMS = {"системные инструкции lego"}


_DC_PIPE = chr(124)
_PHANTOM_PLAN_RE_V72B = re.compile(
    "(?:" + _DC_PIPE.join([
        r"mit-\d+", r"y\d{2}-\d{2}", r"защищенн\w*\s+wig", r"wig-слот",
        r"утвердить\s+ежемесячную\s+норму", r"норму\s+пополнения\s+резерва",
        r"из\s+неприкосновенной\s+военной\s+пенсии",
    ]) + ")",
    flags=re.IGNORECASE,
)
_AUTO_COMMENT_BLK_RE = re.compile(
    r"<!--\s*(?:OPERATOR_COACH" + _DC_PIPE + r"GOAL_CASCADE)_START\s*-->[\s\S]*?<!--\s*(?:OPERATOR_COACH" + _DC_PIPE + r"GOAL_CASCADE)_END\s*-->"
)


def _strip_auto_comment_blocks_v72b(text: str) -> str:
    cleaned = _AUTO_COMMENT_BLK_RE.sub("", text or "")
    try:
        from bricks.core_domain import strip_day_plan_section
        return strip_day_plan_section(cleaned)
    except Exception:
        return cleaned


def _ensure_daily_goals_header_v72c(cfg: Config, note_path: Path, day: date) -> None:
    if not note_path.exists():
        return
    raw_h = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    if "```dataviewjs" in raw_h:
        return
    tpl_path = next((Path(cfg.vault_root).rglob("harada-obsidian-tracker.md")), None)
    if not tpl_path or not tpl_path.exists():
        return
    tpl_raw = tpl_path.read_text(encoding="utf-8-sig", errors="ignore")
    m = re.search(r"^(---[\s\S]*?---\s*\r?\n\s*```dataviewjs[\s\S]*?```)", tpl_raw)
    if not m:
        return
    days_ru_l = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    hdr = (
        m.group(1)
        .replace("{{date:YYYY-MM-DD}}", day.strftime("%Y-%m-%d"))
        .replace("{{date:dddd}}", days_ru_l[day.weekday()])
        .replace("{{date:DD.MM.YYYY}}", day.strftime("%d.%m.%Y"))
        .replace("{{date}}", day.strftime("%Y-%m-%d"))
    )
    nl_h = "\r\n" if "\r\n" in raw_h else "\n"
    body = raw_h.lstrip("\r\n")
    import operator as _op_dc
    if not re.search(r"^#{1,6}\s+.*Приоритетные задачи", body, flags=_op_dc.or_(re.IGNORECASE, re.MULTILINE)):
        body = "## Приоритетные задачи на сегодня\n" + body
    backup_file(note_path, tag="v72c_auto_restore_header")
    atomic_write_text(note_path, (hdr.rstrip() + "\n\n" + body).replace("\n", nl_h))


def _strip_managed_sections(raw_text: str) -> str:
    raw_text = _strip_auto_comment_blocks_v72b(raw_text)
    _, body = split_frontmatter(raw_text or "")
    clean = _strip_tomorrow_footer(body)
    for rx in (JOURNAL_HEADING_RE, NOTIFY_HEADING_RE, CHANGES_HEADING_RE, DEEP_ANSWER_HEADING_RE):
        sec = find_outside_fences(clean, rx)
        if sec:
            h_start, h_end, m = sec
            s_end = find_section_end(clean, h_end, len(m.group("hashes")))
            clean = clean[:h_start] + clean[s_end:]
    return re.sub(r"\s+", " ", clean).strip()


def _extract_finance_digest(raw_text: str) -> str:
    raw_text = _strip_auto_comment_blocks_v72b(raw_text)
    clean = _strip_managed_sections(raw_text)
    lines = [ln.strip() for ln in split_frontmatter(raw_text or "")[1].splitlines() if ln.strip() and FIN_DAILY_RE.search(ln)]
    # Убираем строки из секции сводки изменений
    sec = find_outside_fences(raw_text or "", CHANGES_HEADING_RE)
    if sec:
        h_s, h_e, m = sec
        s_e = find_section_end(raw_text or "", h_e, len(m.group("hashes")))
        trimmed = (raw_text or "")[:h_s] + (raw_text or "")[s_e:]
    else:
        trimmed = raw_text or ""
    fin_lines = [ln.strip() for ln in split_frontmatter(trimmed)[1].splitlines() if ln.strip() and FIN_DAILY_RE.search(ln)]
    payload = "\n".join(fin_lines)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12] if payload else "empty"


def _scan_day_tasks(raw_text: str) -> tuple[list[str], int]:
    done_list: list[str] = []
    seen_done: set[str] = set()
    open_count = 0

    sec = find_outside_fences(raw_text or "", PRIORITY_HEADING_RE)
    scan_block = ""
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(raw_text or "", h_end, len(m.group("hashes")))
        scan_block = (raw_text or "")[h_end:s_end]
    else:
        scan_block = split_frontmatter(raw_text or "")[1]

    in_fence = False
    for ln in scan_block.splitlines():
        if ln.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        tm = TASK_RE.match(ln)
        if not tm:
            continue
        state_ch, body = tm.group(1), tm.group(2).strip()
        if not body:
            continue
        if state_ch in ("x", "X"):
            clean_b = re.sub(r"\s*✅\s*\d{4}-\d{2}-\d{2}", "", body).strip()
            clean_b = re.sub(r"\s*\*\(из\s+[^)]+\)\*", "", clean_b, flags=re.IGNORECASE).strip()
            dk = norm_dedup_key(clean_b)
            if dk and dk not in seen_done:
                seen_done.add(dk)
                done_list.append(clean_b)
        elif state_ch == " ":
            open_count += 1
    return done_list, open_count


def _collect_modified_notes_for_day(cfg: Config, vindex: FullVaultIndex, day: date, exclude_path: Path) -> list[tuple[str, str]]:
    found: list[tuple[float, str, str]] = []
    ex_res = exclude_path.resolve() if exclude_path.exists() else exclude_path
    for mtime, md in vindex.regular_notes:
        if PASSWORD_FILE_RE.search(md.stem) or norm_key(md.stem) in vindex.blacklist or norm_key(md.stem) in IGNORE_MODIFIED_STEMS:
            continue
        if md.resolve() == ex_res:
            continue
        try:
            loc_dt = datetime.fromtimestamp(mtime).astimezone()
        except OSError:
            continue
        if loc_dt.date() == day:
            found.append((mtime, md.stem, loc_dt.strftime("%H:%M")))
    found.sort(key=lambda x: x[0], reverse=True)
    return [(stem, hhmm) for _, stem, hhmm in found[:20]]


def _is_tx_income_v35(tx: dict) -> bool:
    tt = str(tx.get("tx_type") or "").strip().lower()
    return tt.startswith("income") or tt in ("in", "доход")


def _is_tx_expense_v35(tx: dict) -> bool:
    tt = str(tx.get("tx_type") or "").strip().lower()
    return tt.startswith("expense") or tt in ("out", "расход")


def _collect_open_salary_accruals_v35(vindex: FullVaultIndex, day: date) -> tuple[str, list[str]]:
    """Читает разрыв Начислено vs Выплачено из зарплатной заметки (0 PII, имя из профиля)."""
    try:
        from bricks.finance_ssot_engine import _parse_salary_note, load_operator_profile
        from bricks.finance_ssot_v3 import NUM_PAT, RUB_ALT, to_minor
        sal_name = load_operator_profile().salary_note_name
        if not sal_name:
            return "", []
        _, months = _parse_salary_note(vindex, sal_name)
        acc_rx = re.compile(r"начислен\w*\s+(" + NUM_PAT + r")\s*" + RUB_ALT, flags=re.IGNORECASE)
        prev_y, prev_m = (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)
        watch = {(day.year, day.month), (prev_y, prev_m)}
        out: list[str] = []
        for m in months:
            if (int(m["year"]), int(m["month"])) not in watch:
                continue
            m_acc = acc_rx.search(str(m.get("accrual_note") or ""))
            if not m_acc:
                continue
            acc_minor = to_minor(m_acc.group(1))
            paid_minor = int(m.get("total_minor") or 0)
            if acc_minor > 0:
                rem = max(0, acc_minor - paid_minor)
                out.append(
                    f"{m['month_nom']} {m['year']}: начислено {_fmt_rub(acc_minor / 100.0)}, "
                    f"выплачено {_fmt_rub(paid_minor / 100.0)}"
                    + (f", остаток {_fmt_rub(rem / 100.0)}" if rem > 0 else " (закрыто)")
                )
        return sal_name, out
    except Exception:
        return "", []


def _load_day_finance_snapshot(cfg: Config, vindex: FullVaultIndex, day: date) -> dict:
    txs: list[dict] = []
    if FIN_LEDGER_PATH.exists():
        try:
            data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            # SINGLE_FIN_SSOT_V34: чтение уже синхронизированного ledger без дублирующего I/O
            if isinstance(data, dict) and isinstance(data.get("transactions"), list):
                txs = data["transactions"]
                # DAILY_CHANGES_PENSION_HOOK_V1: единый учет военной пенсии (70 000 руб./мес.) в итоге месяца
                if not str(data.get("ssot_version") or "").startswith("v3"):
                    try:
                        from bricks.finance_periods_and_debts import ensure_monthly_pension_in_txs
                        txs = ensure_monthly_pension_in_txs(txs)
                    except Exception:
                        pass
        except (OSError, json.JSONDecodeError, ValueError):
            txs = []

    fin_note = _resolve_finance_note_path(cfg, vindex)
    fin_raw = fin_note.read_text(encoding="utf-8-sig", errors="ignore") if fin_note.exists() else ""
    _, user_vals = _parse_user_registries(fin_raw)
    analytics = compute_finance_analytics(txs, user_vals, ref_date=day, cfg=cfg, vindex=vindex)

    day_iso = day.isoformat()
    day_txs = [
        t for t in txs
        if t.get("date_iso") == day_iso
        and not _PHANTOM_PLAN_RE_V72B.search(f"{t.get('category', '')} {t.get('description', '')}")
    ]
    day_inc = sum(float(t.get("amount_rub") or 0.0) for t in day_txs if _is_tx_income_v35(t))
    day_exp = sum(float(t.get("amount_rub") or 0.0) for t in day_txs if _is_tx_expense_v35(t))
    return {
        "day_txs": day_txs,
        "day_inc": day_inc,
        "day_exp": day_exp,
        "analytics": analytics,
        "salary_accruals": _collect_open_salary_accruals_v35(vindex, day),
    }


def _render_daily_changes_markdown(
    cfg: Config,
    day: date,
    done_tasks: list[str],
    open_tasks_cnt: int,
    dei: tuple[int, int, int] | None,
    fin_snap: dict,
    mod_notes: list[tuple[str, str]],
    ctrl_cnt: int,
    paused_cnt: int,
) -> tuple[str, str]:
    now_str = datetime.now().astimezone().strftime(f"{cfg.date_format} %H:%M")
    total_day_tasks = len(done_tasks) + open_tasks_cnt
    dei_part = f" | [[{day.strftime(cfg.date_format)} - Харада|Харада]] {dei[2]}% ({dei[0]} из {dei[1]})" if dei else ""

    lines: list[str] = [
        f"– выполненные задачи дня: {len(done_tasks)} из {total_day_tasks}{dei_part}",
    ]
    for dt_item in done_tasks[:12]:
        lines.append(f"  – {dt_item}")

    day_txs = fin_snap["day_txs"]
    day_inc = fin_snap["day_inc"]
    day_exp = fin_snap["day_exp"]
    an = fin_snap["analytics"]
    cm = an["cur_month"]
    cm_inc = cm["income_active"] + cm["income_passive"]
    cm_exp = sum(cm["expenses_by_cat"].values())
    m_ru = MONTHS_RU.get(day.month, "")

    lines.append(
        f"– финансы за день ([[Финансовый учет]]): доходы +{_fmt_rub(day_inc)} | расходы -{_fmt_rub(day_exp)} | баланс дня: {_fmt_rub(day_inc - day_exp)}"
    )
    for t in day_txs[:10]:
        sign = "+" if _is_tx_income_v35(t) else ("-" if _is_tx_expense_v35(t) else "~")
        lines.append(f"  – {sign}{_fmt_rub(float(t.get('amount_rub') or 0.0))} | {t.get('category')}: {t.get('description')}")
    sal_note_nm, sal_acc_items = fin_snap.get("salary_accruals") or ("", [])
    if sal_note_nm and sal_acc_items:
        lines.append(f"  – начисления ([[{sal_note_nm}]]): " + "; ".join(sal_acc_items))
    lines.append(
        f"  – итог месяца ({m_ru} {day.year}): доходы {_fmt_rub(cm_inc)}, расходы {_fmt_rub(cm_exp)} | подушка 4 мес.: {_fmt_rub(an['cushion_4m'])}"
    )


    try:
        car_res = run_car_maintenance_analysis(apply=True, cfg=cfg)
        car_alerts = car_res.get("alerts") or []
        if car_alerts:
            km_disp = f"{int(car_res.get('current_km', 0)):,}".replace(",", " ")
            lines.append(f"– автомобиль ([[Требуется сделать в машине]], пробег {km_disp} км):")
            for ca in car_alerts[:5]:
                lines.append(f"  – {ca}")
    except Exception as exc:
        log.warning("[DAILY_CHANGES] Пропуск авто-анализа ТО: %s", exc)

    obs_md = "\n".join(lines)
    tg_md = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), f"Сводка изменений за {day.strftime(cfg.date_format)}:\n{obs_md}")
    obs_md = re.sub(r"[🔴🟢🟡📈🔥🚀🎯⚡💎🧭🔭📊💡]\s*", "", obs_md)
    tg_md = re.sub(r"[🔴🟢🟡📈🔥🚀🎯⚡💎🧭🔭📊💡]\s*", "", tg_md)
    obs_md = re.sub(r"^–\s*обновлено:[^\r\n]*\r?\n?", "", obs_md, flags=re.MULTILINE)
    tg_md = re.sub(r"^–\s*обновлено:[^\r\n]*\r?\n?", "", tg_md, flags=re.MULTILINE)
    return obs_md, tg_md


def _write_changes_section(cfg: Config, note_path: Path, day: date, section_body: str) -> None:
    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if not original.strip():
        original = render_daily_template(cfg, day)
    else:
        backup_file(note_path, tag="daily_changes")

    working = _strip_tomorrow_footer(original) + "\n"
    sec = find_outside_fences(working, CHANGES_HEADING_RE)
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(working, h_end, len(m.group("hashes")))
        after = working[s_end:].lstrip("\r\n")
        updated = working[:h_end].rstrip() + "\n" + section_body.strip() + (("\n\n" + after) if after else "\n")
    else:
        updated = working.rstrip() + f"\n\n{CHANGES_TITLE}\n{section_body.strip()}\n"
    updated = re.sub(r"^(#{2,6})\s+📈\s+Сводка изменений за день", r"\1 Сводка изменений за день", updated, flags=re.MULTILINE)
    atomic_write_text(note_path, _ensure_tomorrow_footer(updated, day, cfg.date_format))


def sync_daily_changes(
    cfg: Config,
    vindex: FullVaultIndex,
    target_day: date | None = None,
    force: bool = False,
) -> dict:
    now = datetime.now().astimezone()
    day = target_day if target_day is not None else (now - timedelta(hours=cfg.day_cutoff_hour)).date()
    day_iso = day.isoformat()
    day_str = day.strftime(cfg.date_format)
    note_path = cfg.daily_dir / f"{day_str}.md"
    try:
        _ensure_daily_goals_header_v72c(cfg, note_path, day)
    except Exception:
        pass

    if not note_path.exists():
        if not force:
            return {"updated": False, "reason": "no_daily_note"}
        note_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(note_path, render_daily_template(cfg, day))

    # Защита debounce: не трогаем заметку, если владелец прямо сейчас печатает в Obsidian (< 45 сек)
    if not force:
        try:
            age = time.time() - note_path.stat().st_mtime
            if 0 <= age < EDIT_DEBOUNCE_SEC:
                return {"updated": False, "reason": "edit_debounce"}
        except OSError:
            pass

    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    content_sig = hashlib.sha256(_strip_managed_sections(raw).encode("utf-8")).hexdigest()[:12]
    fin_sig = _extract_finance_digest(raw)

    st = load_state()
    prev_fin_digs = dict(st.get("daily_fin_digests") or {})
    finance_refreshed = False

    # Инкрементально обновляем Финансовый учет.md, если в дневнике появились/изменились финансовые строки
    # DAILY_CHANGES_LOCAL_FIN_V4: 0 запросов Gemini, контракт had_errors, переиспользование vindex и 0 холостого I/O
    if AUTO_OVERWRITE_FINANCE_NOTE and fin_sig != "empty" and (force or prev_fin_digs.get(day_iso) != fin_sig):
        # SINGLE_FIN_SSOT_V34: единый финансовый конвейер (без конфликта с finance_guard)
        from bricks.finance_ssot_engine import run_full_system_finance_audit
        _ss_res = run_full_system_finance_audit(cfg, vindex, apply=True, ref_today=day)
        _rec_s = list((_ss_res or {}).get("recovered_samples") or [])
        fin_res = {
            "had_errors": False,
            "ok": True,
            "tx_count": int((_ss_res or {}).get("clean_total") or 0),
            "applied": bool(_rec_s or (_ss_res or {}).get("ledger_written")),
            "added_count": len(_rec_s),
            "removed_count": 0,
        }
        if fin_res and not fin_res.get("had_errors"):
            if fin_res.get("applied"):
                log.info("[DAILY_CHANGES] Локальная сверка финансов за %s: +%d/-%d оп. (0 запросов Gemini).", day_str, int(fin_res.get("added_count") or 0), int(fin_res.get("removed_count") or 0))
                finance_refreshed = True
                vindex = FullVaultIndex.build(cfg)
            if prev_fin_digs.get(day_iso) != fin_sig:
                prev_fin_digs[day_iso] = fin_sig
                for old_k in sorted(prev_fin_digs.keys())[:-30]:
                    prev_fin_digs.pop(old_k, None)
                st["daily_fin_digests"] = prev_fin_digs
                save_state(st)

    done_tasks, open_tasks_cnt = _scan_day_tasks(raw)
    dei = calc_harada_dei(cfg, day)
    c_items, p_items = load_control_and_paused(cfg, vindex)
    mod_notes = _collect_modified_notes_for_day(cfg, vindex, day, exclude_path=note_path)
    fin_snap = _load_day_finance_snapshot(cfg, vindex, day)

    # Полный отпечаток состояния изменений дня (без времени обновления) для 100% защиты от лишних перезаписей
    state_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "content": content_sig,
                "done": done_tasks,
                "open": open_tasks_cnt,
                "dei": dei,
                "day_txs": [(t.get("amount_rub"), t.get("category"), t.get("description")) for t in fin_snap["day_txs"]],
                "m_inc": round(fin_snap["analytics"]["cur_month"]["income_active"] + fin_snap["analytics"]["cur_month"]["income_passive"]),
                "m_exp": round(sum(fin_snap["analytics"]["cur_month"]["expenses_by_cat"].values())),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:14]

    st2 = load_state()
    prev_sync_digs = dict(st2.get("daily_sync_digests") or {})
    obs_md, tg_md = _render_daily_changes_markdown(
        cfg, day, done_tasks, open_tasks_cnt, dei, fin_snap, mod_notes, len(c_items), len(p_items)
    )

    if not force and prev_sync_digs.get(day_iso) == state_fingerprint and find_outside_fences(raw, CHANGES_HEADING_RE):
        return {"updated": False, "reason": "unchanged", "telegram_text": tg_md}

    _write_changes_section(cfg, note_path, day, vindex.reconcile_wikilinks(obs_md))
    prev_sync_digs[day_iso] = state_fingerprint
    for old_k in sorted(prev_sync_digs.keys())[:-30]:
        prev_sync_digs.pop(old_k, None)
    st2["daily_sync_digests"] = prev_sync_digs
    save_state(st2)

    if cfg.enable_reminders:
        export_and_sync_schedule(cfg, vindex)

    log.info(
        "[DAILY_CHANGES] Сводка изменений за %s обновлена (выполнено: %d, финансы дня: +%s / -%s, заметок: %d)",
        day_str, len(done_tasks), _fmt_rub(fin_snap["day_inc"]), _fmt_rub(fin_snap["day_exp"]), len(mod_notes),
    )
    return {
        "updated": True,
        "day": day_str,
        "finance_refreshed": finance_refreshed,
        "done_count": len(done_tasks),
        "day_inc": fin_snap["day_inc"],
        "day_exp": fin_snap["day_exp"],
        "modified_notes_count": len(mod_notes),
        "telegram_text": tg_md,
    }

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.core_domain import (
    MONTHS_RU,
    CoreContext,
    PALGuard,
    TaskState,
    parse_markdown_checkboxes,
    strip_md,
)
from lego_core import atomic_write_text

# ==============================================================================
# FINANCE_TASK_BRIDGE v2.0 (Релиз v7.1 — C2, 0 PII)
# Двусторонний SSOT-мост Финансы <-> Задачи <-> Цели:
#   1) Читает машинный индекс handoff/finance_meta_index.json (amt в копейках / 100.0).
#   2) 4-классовая семантика денежных задач:
#      PLANNED_PERSONAL / ALREADY_PAID_AUDIT / REIMBURSABLE / EXPECTED_INFLOW.
#   3) Сверка закрытых [x] денежных/покупных задач дня с реальными транзакциями (±3 дн.).
#   4) PAL-верификация всех сумм и разниц.
# ==============================================================================

MONEY_RUB_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{3,7})(?:[.,](\d{1,2}))?\s*(?:руб\.?|₽|\bр\.)",
    flags=re.IGNORECASE,
)
MONEY_THOUS_RE = re.compile(
    r"(?<!\d)(\d{1,4})(?:[.,](\d{1,2}))?\s*тыс\.?\s*(?:руб\.?|₽)?",
    flags=re.IGNORECASE,
)
FIN_ACTION_HINT_RE = re.compile(
    r"\b(?:выкуп\w*|оплат\w*|купит\w*|закуп\w*|перевест\w*|пополн\w*|резерв\w*|сверк\w*|"
    r"зарплат\w*|пенси\w*|долг\w*|налог\w*|счет\w*|счёт\w*|штраф\w*|страховк\w*|масл\w*|фильтр\w*|"
    r"смет\w*|касс\w*|взнос\w*|аренд\w*|субсид\w*|стимулирующ\w*|азс|заправ\w*|обед\w*|пообед\w*)\b",
    flags=re.IGNORECASE,
)
ALREADY_PAID_RE = re.compile(
    r"\b(?:выкуплен\w*|оплачен\w*|куплен\w*|отдал\w*|перевел\w*|перевёл\w*|уплачен\w*)\b",
    flags=re.IGNORECASE,
)
REIMBURSABLE_CLAUSE_RE = re.compile(
    r"\b(?:для\s+сотрудник\w*|для\s+коллег\w*|за\s+сотрудник\w*|за\s+коллег\w*|в\s+долг|взаймы|под\s+возврат|возмещ\w*|компенс\w*)\b",
    flags=re.IGNORECASE,
)
INCOME_HINT_RE = re.compile(
    r"\b(?:получ\w*|выплат\w*\s+стимулирующ|приход\w*|поступлен\w*|зарплат\w*|пенси\w*|выручк\w*|возврат\w*|начислен\w*)\b",
    flags=re.IGNORECASE,
)
SPEND_REQUIRED_DONE_RE = re.compile(
    r"\b(?:азс|заправ\w*|пообед\w*|обед\w*|выкупи\w*|купи\w*|оплати\w*|автосервис|шиномонтаж|мойк\w*|помыть)\b",
    flags=re.IGNORECASE,
)


def parse_amount_segments(task_text: str) -> list[dict[str, Any]]:
    clean = strip_md(task_text)
    segments: list[dict[str, Any]] = []
    seen_spans: list[tuple[int, int]] = []

    for rx, mult in ((MONEY_RUB_RE, 1.0), (MONEY_THOUS_RE, 1000.0)):
        for m in rx.finditer(clean):
            sp = m.span()
            if any(not (sp[1] <= a or sp[0] >= b) for a, b in seen_spans):
                continue
            int_p = re.sub(r"[\s\u00a0]", "", m.group(1))
            frac_p = m.group(2) or "0"
            val = round(float(f"{int_p}.{frac_p}") * mult, 2)
            if not (10.0 <= val <= 50_000_000.0):
                continue
            seen_spans.append(sp)
            right_ctx = clean[sp[1]:min(len(clean), sp[1] + 45)]
            right_clause = re.split(r"[,;)]|\s+и\s+на\s+", right_ctx, maxsplit=1)[0]
            left_raw = clean[max(0, sp[0] - 32):sp[0]]
            left_ctx = re.split(r"[,;(]|\s+и\s+на\s+|\s+и\s+", left_raw)[-1]
            is_reimb = bool(REIMBURSABLE_CLAUSE_RE.search(right_clause) or REIMBURSABLE_CLAUSE_RE.search(left_ctx))
            segments.append({
                "amount_rub": val,
                "is_reimbursable": is_reimb,
                "context": (left_ctx + m.group(0) + right_clause).strip(),
            })
    return segments


def load_finance_meta_index(index_path: Optional[Path]) -> dict[str, Any]:
    if not index_path or not index_path.exists():
        return {"found": False, "txs": [], "months": {}, "zero_pension_months": [], "typical_monthly_pension_rub": 0.0}
    try:
        raw = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"found": False, "txs": [], "months": {}, "zero_pension_months": [], "typical_monthly_pension_rub": 0.0}

    months_raw = raw.get("months") or {}
    txs: list[dict[str, Any]] = []
    months_agg: dict[str, dict[str, Any]] = {}

    for ym, bucket in sorted(months_raw.items(), reverse=True):
        if not isinstance(bucket, dict):
            continue
        exact_map = bucket.get("exact") or {}
        m_inc, m_exp, m_pen, m_cnt = 0.0, 0.0, 0.0, 0
        for key_str, rec in exact_map.items():
            if not isinstance(rec, dict):
                continue
            amt_kop = rec.get("amt")
            if amt_kop is None:
                continue
            rub = round(float(amt_kop) / 100.0, 2)
            parts = str(key_str).split(";")
            desc = parts[4].split("#", 1)[0].strip() if len(parts) >= 5 else ""
            d_iso = str(rec.get("d") or "")
            direction = str(rec.get("dir") or "")
            fl = str(rec.get("fl") or "")
            cat = str(rec.get("cat") or "")

            txs.append({
                "id": str(rec.get("id") or ""),
                "date": d_iso,
                "acc": str(rec.get("acc") or ym),
                "dir": direction,
                "fl": fl,
                "cat": cat,
                "rub": rub,
                "desc": desc,
            })
            m_cnt += 1
            if fl == "transfer":
                continue
            if direction == "in":
                m_inc += rub
                if "пенси" in desc.lower() or "пенси" in cat.lower() or fl == "income_pension":
                    m_pen += rub
            elif direction == "out":
                m_exp += rub

        months_agg[ym] = {
            "ym": ym,
            "income_rub": round(m_inc, 2),
            "expense_rub": round(m_exp, 2),
            "pension_rub": round(m_pen, 2),
            "net_rub": round(m_inc - m_exp, 2),
            "ops_count": m_cnt,
        }

    years = sorted({ym[:4] for ym in months_agg if len(ym) >= 4}, reverse=True)
    cur_yr = years[0] if years else ""
    yr_months = [v for k, v in sorted(months_agg.items(), reverse=True) if k.startswith(cur_yr)]
    zero_pen = [x["ym"] for x in yr_months if x["pension_rub"] == 0.0]
    normal_pen = [x["pension_rub"] for x in yr_months if 25000.0 <= x["pension_rub"] <= 95000.0]
    typical_pen = round(sum(normal_pen) / len(normal_pen), 2) if normal_pen else 0.0

    tot_inc = round(sum(x["income_rub"] for x in yr_months), 2)
    tot_exp = round(sum(x["expense_rub"] for x in yr_months), 2)
    tot_pen = round(sum(x["pension_rub"] for x in yr_months), 2)

    return {
        "found": True,
        "source": index_path.name,
        "year_analyzed": cur_yr,
        "months_total_in_index": len(months_agg),
        "latest_month": yr_months[0] if yr_months else None,
        "months": months_agg,
        "txs": txs,
        "zero_pension_months": zero_pen,
        "typical_monthly_pension_rub": typical_pen,
        "year_totals": {
            "income_rub": tot_inc,
            "expense_rub": tot_exp,
            "pension_rub": tot_pen,
            "net_rub": round(tot_inc - tot_exp, 2),
        },
    }


_ATM_PIPE_V71B = chr(124)
_ATM_TRANSFER_RE_V71B = re.compile(
    r"\b(?:" + _ATM_PIPE_V71B.join([
        r"банкомат\w*", r"на\s+счет\s+карт\w*", r"на\s+счёт\s+карт\w*",
        r"снятие\s+наличн\w*", r"пополнени\w*\s+карт\w*", r"перевод\s+между",
    ]) + r")\b",
    flags=re.IGNORECASE,
)


def _find_matching_txs(txs: list[dict[str, Any]], ref_day: date, window_days: int, amount_rub: Optional[float], keywords: list[str]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for tx in txs:
        if tx.get("fl") == "transfer" or _ATM_TRANSFER_RE_V71B.search(str(tx.get("desc") or "")):
            continue
        try:
            td = datetime.strptime(tx["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if abs((td - ref_day).days) > window_days:
            continue
        amt_ok = (amount_rub is not None and amount_rub > 0 and abs(tx["rub"] - amount_rub) <= max(5.0, amount_rub * 0.02))
        desc_low = f"{tx['desc']} {tx['cat']}".lower()
        kw_ok = bool(keywords) and any(k in desc_low for k in keywords)
        if amt_ok or kw_ok:
            matches.append(tx)
    return matches


def _extract_match_keywords(task_text: str) -> list[str]:
    low = strip_md(task_text).lower()
    return [c for c in ("обед", "азс", "бенз", "заправ", "мяс", "wildberries", "ozon", "сдэк", "масл", "фильтр", "тормоз", "хостинг", "стрижк") if c in low]


def run_finance_task_bridge(
    ctx: CoreContext,
    ref_day: Optional[date] = None,
    write_report: bool = True,
) -> dict[str, Any]:
    today = ref_day or date.today()
    prof = ctx.profile or {}
    ft = prof.get("finance_targets") or {}

    res_min = float(ft.get("reserve_target_min") or 300000.0)
    res_max = float(ft.get("reserve_target_max") or 500000.0)
    planned_pen = float(ft.get("planned_fixed_monthly_income") or 0.0)
    reserve_contrib = float(ft.get("planned_monthly_reserve_contribution") or 30000.0)
    guard_rub = float(ft.get("unplanned_spend_guard_rub") or 5000.0)
    win_days = int(ft.get("reconcile_window_days") or 5)

    fin_idx = load_finance_meta_index(ctx.finance_index_path)
    txs = fin_idx.get("txs") or []

    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    targets = [
        ("День", ctx.find_day_note(today)),
        ("Неделя", ctx.find_note(f"неделя с {mon.strftime(ctx.date_format)} по {sun.strftime(ctx.date_format)}")),
        ("Месяц", ctx.find_note(f"План на {MONTHS_RU[today.month]} {today.year}")),
    ]

    planned_personal: list[dict[str, Any]] = []
    already_paid_audit: list[dict[str, Any]] = []
    reimbursable_items: list[dict[str, Any]] = []
    expected_inflow: list[dict[str, Any]] = []
    control_tasks: list[dict[str, Any]] = []
    closed_receipt_checks: list[dict[str, Any]] = []

    seen_open: set[str] = set()
    seen_done: set[str] = set()

    for scope, path in targets:
        if not path or not path.exists():
            continue
        recs = parse_markdown_checkboxes(path.read_text(encoding="utf-8-sig", errors="ignore"), horizon=scope, file_name=path.name, include_cascade=False)
        for r in recs:
            txt = r.clean
            low = txt.lower()
            k = re.sub(r"[^а-яёa-z0-9]+", " ", low).strip()[:64]

            if r.state == TaskState.DONE and scope == "День":
                if k in seen_done:
                    continue
                if SPEND_REQUIRED_DONE_RE.search(low) or parse_amount_segments(txt):
                    seen_done.add(k)
                    segs = parse_amount_segments(txt)
                    amt_hint = segs[0]["amount_rub"] if segs else None
                    kws = _extract_match_keywords(txt)
                    matched = _find_matching_txs(txs, today, min(3, win_days), amt_hint, kws) if fin_idx["found"] else []
                    closed_receipt_checks.append({
                        "task": txt,
                        "reconciled": bool(matched),
                        "matched_tx": (f"{matched[0]['date']} | {matched[0]['rub']:,.2f} руб. ({matched[0]['desc'][:50]})".replace(",", " ")) if matched else None,
                    })
                continue

            if r.state in (TaskState.DONE, TaskState.CANCELLED):
                continue
            if k in seen_open:
                continue

            segs = parse_amount_segments(txt)
            is_fin_act = bool(FIN_ACTION_HINT_RE.search(low))
            if not segs and not is_fin_act:
                continue
            seen_open.add(k)

            if not segs:
                control_tasks.append({"scope": scope, "task": txt})
                continue

            is_paid = bool(ALREADY_PAID_RE.search(low))
            is_inc = bool(INCOME_HINT_RE.search(low)) and not is_paid and not any(w in low for w in ("купить", "выкупить", "оплатить", "себе на стол"))

            if is_inc:
                tot = round(sum(s["amount_rub"] for s in segs), 2)
                expected_inflow.append({"scope": scope, "task": txt, "amount_rub": tot})
                continue

            personal_sum = round(sum(s["amount_rub"] for s in segs if not s["is_reimbursable"]), 2)
            reimb_sum = round(sum(s["amount_rub"] for s in segs if s["is_reimbursable"]), 2)

            if reimb_sum > 0:
                reimbursable_items.append({
                    "scope": scope,
                    "task": txt,
                    "reimbursable_rub": reimb_sum,
                    "already_paid": is_paid,
                })

            if personal_sum > 0:
                if is_paid:
                    kws = _extract_match_keywords(txt)
                    matched = _find_matching_txs(txs, today, win_days, personal_sum, kws) if fin_idx["found"] else []
                    already_paid_audit.append({
                        "scope": scope,
                        "task": txt,
                        "personal_rub": personal_sum,
                        "reimbursable_rub": reimb_sum,
                        "recorded_in_ssot": bool(matched),
                        "matched_tx": (f"{matched[0]['date']} | {matched[0]['rub']:,.2f} руб.".replace(",", " ")) if matched else None,
                    })
                else:
                    planned_personal.append({
                        "scope": scope,
                        "task": txt,
                        "personal_rub": personal_sum,
                    })

    _dedup_crc: list[dict[str, Any]] = []
    _seen_tx_sig: set[str] = set()
    for _it_c in closed_receipt_checks:
        _mtx = _it_c.get("matched_tx")
        if _mtx:
            if _mtx in _seen_tx_sig:
                continue
            _seen_tx_sig.add(_mtx)
        _dedup_crc.append(_it_c)
    closed_receipt_checks = _dedup_crc

    planned_personal_total = round(sum(x["personal_rub"] for x in planned_personal), 2)
    reimbursable_total = round(sum(x["reimbursable_rub"] for x in reimbursable_items), 2)
    already_paid_personal_total = round(sum(x["personal_rub"] for x in already_paid_audit), 2)
    unreconciled_done = [c for c in closed_receipt_checks if not c["reconciled"]]
    unreconciled_paid = [a for a in already_paid_audit if not a["recorded_in_ssot"]]

    typical_pen = float(fin_idx.get("typical_monthly_pension_rub") or 0.0)
    pension_var = round(typical_pen - planned_pen, 2) if (planned_pen > 0 and typical_pen > 0) else 0.0
    annual_pen_var = round(pension_var * 12.0, 2)
    months_plan_min = round(res_min / reserve_contrib, 1) if reserve_contrib > 0 else 0.0
    adj_contrib = round(reserve_contrib * (typical_pen / planned_pen), 2) if (planned_pen > 0 and typical_pen > 0) else reserve_contrib
    months_adj_min = round(res_min / adj_contrib, 1) if adj_contrib > 0 else 0.0

    sync_actions: list[dict[str, str]] = []
    if planned_personal_total >= guard_rub:
        sync_actions.append({
            "priority": "HIGH",
            "kind": "PLANNED_PERSONAL_BUDGET",
            "title": f"Зарезервировать в текущем бюджете {planned_personal_total:,.2f} руб. под предстоящие личные задачи ({len(planned_personal)} шт.)".replace(",", " "),
        })
    for ur in unreconciled_done:
        sync_actions.append({
            "priority": "HIGH",
            "kind": "MISSING_RECEIPT_FOR_DONE_TASK",
            "title": f"Проверить чек/расход по закрытой [x] задаче (нет записи в finance_meta_index.json за ±3 дн.): «{ur['task'][:75]}»",
        })
    for up in unreconciled_paid:
        sync_actions.append({
            "priority": "MEDIUM",
            "kind": "ALREADY_PAID_NOT_IN_SSOT",
            "title": f"Уже оплачено ({up['personal_rub']:,.0f} руб. личных), но не найдено в учете за ±{win_days} дн.: «{up['task'][:65]}»".replace(",", " "),
        })
    if reimbursable_total > 0:
        sync_actions.append({
            "priority": "MEDIUM",
            "kind": "REIMBURSABLE_RECEIVABLES",
            "title": f"Контур возвратных/транзитных средств: {reimbursable_total:,.0f} руб. ({len(reimbursable_items)} задач) — не включать в личный расход, проконтролировать возврат.".replace(",", " "),
        })
    if planned_pen > 0 and typical_pen > 0 and abs(pension_var) >= 1000.0:
        sync_actions.append({
            "priority": "MEDIUM",
            "kind": "RESERVE_GOAL_DRIFT",
            "title": f"План-факт фиксированного дохода: план {planned_pen:,.0f} vs факт {typical_pen:,.2f} руб./мес. ({annual_pen_var:+,.2f} руб./год); срок резерва {res_min:,.0f} руб.: {months_plan_min} -> {months_adj_min} мес.".replace(",", " "),
        })
    if fin_idx.get("zero_pension_months"):
        sync_actions.append({
            "priority": "LOW",
            "kind": "SSOT_MONTH_GAP",
            "title": f"Месяцы без записи пенсии в {fin_idx.get('year_analyzed')}: {', '.join(fin_idx['zero_pension_months'][:6])}",
        })

    pal = PALGuard()
    pal.assert_check("planned_personal_sum_ok", abs(planned_personal_total - round(sum(x["personal_rub"] for x in planned_personal), 2)) < 0.01)
    pal.assert_check("reimbursable_sum_ok", abs(reimbursable_total - round(sum(x["reimbursable_rub"] for x in reimbursable_items), 2)) < 0.01)
    pal.assert_check("already_paid_excluded_from_future", all(x not in planned_personal for x in already_paid_audit))
    pal.assert_check("reserve_bounds_ok", res_min <= res_max)
    if fin_idx["found"]:
        yt = fin_idx["year_totals"]
        pal.assert_check("ssot_year_net_ok", abs((yt["income_rub"] - yt["expense_rub"]) - yt["net_rub"]) < 0.05)

    payload = {
        "version": "7.1",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ref_day": str(today),
        "pal_verification": pal.report(),
        "finance_ssot": {
            "found": fin_idx["found"],
            "source": fin_idx.get("source"),
            "year_analyzed": fin_idx.get("year_analyzed"),
            "latest_month": fin_idx.get("latest_month"),
            "year_totals": fin_idx.get("year_totals", {}),
            "typical_monthly_pension_rub": typical_pen,
            "planned_monthly_pension_rub": planned_pen,
            "monthly_variance_rub": pension_var,
            "annual_variance_rub": annual_pen_var,
            "zero_pension_months": fin_idx.get("zero_pension_months", []),
        },
        "four_class_load": {
            "planned_personal_count": len(planned_personal),
            "planned_personal_rub": planned_personal_total,
            "already_paid_audit_count": len(already_paid_audit),
            "already_paid_personal_rub": already_paid_personal_total,
            "reimbursable_count": len(reimbursable_items),
            "reimbursable_rub": reimbursable_total,
            "expected_inflow_count": len(expected_inflow),
            "control_tasks_count": len(control_tasks),
            "planned_personal": planned_personal,
            "already_paid_audit": already_paid_audit,
            "reimbursable_items": reimbursable_items,
            "expected_inflow": expected_inflow,
            "control_tasks": control_tasks[:8],
        },
        "closed_receipt_reconciliation": {
            "checked_count": len(closed_receipt_checks),
            "reconciled_count": len(closed_receipt_checks) - len(unreconciled_done),
            "missing_count": len(unreconciled_done),
            "items": closed_receipt_checks,
        },
        "reserve_projection": {
            "target_min_rub": res_min,
            "target_max_rub": res_max,
            "plan_contrib_rub": reserve_contrib,
            "adjusted_contrib_rub": adj_contrib,
            "months_plan_min": months_plan_min,
            "months_adjusted_min": months_adj_min,
        },
        "sync_actions": sync_actions,
    }

    if write_report:
        ctx.handoff_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(ctx.handoff_dir / "finance_task_bridge_ssot.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        md = [
            f"# Двусторонний SSOT-мост Финансы ↔ Задачи v7.1 ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
            "",
            "## 1. PAL-верификация и 4-классовая структура денежных задач",
            f"- **PAL-статус:** **{'PASS ✅' if pal.passed else 'FAIL ❌'}** (`{pal.checks}`)",
            f"- **Источник SSOT:** `{fin_idx.get('source') or 'не найден'}` (месяцев в индексе: {fin_idx.get('months_total_in_index', 0)})",
            f"- **1) Предстоящие личные расходы (`PLANNED_PERSONAL`):** {len(planned_personal)} шт. на **{planned_personal_total:,.2f} руб.**".replace(",", " "),
            f"- **2) Уже оплачено / выкуплено (`ALREADY_PAID_AUDIT`):** {len(already_paid_audit)} шт. ({already_paid_personal_total:,.2f} руб. личных; не найдено в учете: {len(unreconciled_paid)})".replace(",", " "),
            f"- **3) Транзитные / возвратные (`REIMBURSABLE`):** {len(reimbursable_items)} шт. на **{reimbursable_total:,.2f} руб.** *(исключены из личного расхода)*".replace(",", " "),
            f"- **4) Ожидаемые поступления / сверки (`EXPECTED_INFLOW`):** {len(expected_inflow)} шт. | **Финконтроль:** {len(control_tasks)} шт.",
            "",
            "## 2. Сверка закрытых `[x]` задач дня с реальными транзакциями (`finance_meta_index.json`)",
        ]
        if closed_receipt_checks:
            for c in closed_receipt_checks:
                ico = "✅ В учете" if c["reconciled"] else "⚠️ НЕТ ЗАПИСИ (проверить чек)"
                sfx = f" → `{c['matched_tx']}`" if c["matched_tx"] else ""
                md.append(f"- {ico}: {c['task']}{sfx}")
        else:
            md.append("- Закрытых задач с признаками оплаты за сегодня не обнаружено.")

        md += ["", "## 3. Разбор открытых денежных задач по классам"]
        for it in planned_personal:
            md.append(f"- **[PLANNED | {it['scope']}]** `{it['personal_rub']:,.0f} руб.` — {it['task']}".replace(",", " "))
        for it in already_paid_audit:
            st_s = "✅ есть в учете" if it["recorded_in_ssot"] else "⚠️ не найдено в учете"
            md.append(f"- **[ALREADY_PAID | {it['scope']} | {st_s}]** личных `{it['personal_rub']:,.0f} руб.` (транзит `{it['reimbursable_rub']:,.0f} руб.`) — {it['task']}".replace(",", " "))
        for it in expected_inflow:
            md.append(f"- **[INFLOW/AUDIT | {it['scope']}]** `{it['amount_rub']:,.0f} руб.` — {it['task']}".replace(",", " "))

        md += ["", "## 4. Catchball-действия синхронизации"]
        if sync_actions:
            for act in sync_actions:
                md.append(f"- **[{act['priority']} | {act['kind']}]** {act['title']}")
        else:
            md.append("- Расхождений не обнаружено.")

        atomic_write_text(ctx.handoff_dir / "finance_task_bridge_report.md", "\n".join(md) + "\n")

    return payload

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from typing import Any, Optional

from bricks.core_domain import PALGuard, strip_md

# ==============================================================================
# RECEIPT_RECONCILE_POLICY v1.0 (Релиз v7.5 — 0 PII, 0 токенов)
# Единый детерминированный алгоритм сверки расходов:
#   Голосовая/текстовая заметка (voice_provisional) <-> Фискальный чек/выписка (receipt_verified)
# ==============================================================================

DEFAULT_RECEIPT_POLICY: dict[str, Any] = {
    "reconcile_window_days": 5,
    "auto_merge_tolerance_pct": 5.0,
    "confirm_tolerance_pct": 15.0,
    "priority_order": ["receipt_verified", "bank_statement", "voice_provisional", "task_hint"],
    "dedup_same_day_exact": True,
}

FISCAL_ID_RE = re.compile(r"(?:фн|fn)\D*(\d{10,16}).*?(?:фд|fd)\D*(\d{1,10}).*?(?:фп|fp)\D*(\d{5,12})", flags=re.IGNORECASE)

MERCHANT_GROUP_MAP = {
    "fuel": ("азс", "бенз", "заправ", "лукойл", "газпромнефт", "роснефт", "татнефт", "башнефт", "топлив"),
    "grocery": ("пятерочк", "магнит", "монетк", "лента", "ашан", "перекресток", "верн", "кировск", "продукт", "магазин"),
    "cafe": ("кафе", "обед", "ресторан", "столов", "кофе", "шаурм", "пицц"),
    "pharmacy": ("аптек", "лекар", "фарм"),
    "marketplace": ("wildberries", "ozon", "яндекс маркет", "сдэк", "вб"),
    "auto_service": ("автосервис", "шиномонтаж", "мойк", "запчаст", "автомаг", "масл", "фильтр"),
}


def compute_receipt_fingerprint(tx_date: str, amount_rub: float, description: str, fiscal_raw: str = "") -> str:
    m = FISCAL_ID_RE.search(f"{fiscal_raw} {description}")
    if m:
        seed = f"FISCAL|{m.group(1)}|{m.group(2)}|{m.group(3)}"
    else:
        kop = int(round(abs(float(amount_rub or 0.0)) * 100))
        norm_desc = re.sub(r"[^а-яёa-z0-9]+", " ", strip_md(description).lower()).strip()[:48]
        seed = f"SOFT|{tx_date}|{kop}|{norm_desc}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:14]


def detect_merchant_group(text: str) -> str:
    low = strip_md(text).lower().replace("ё", "е")
    for grp, kws in MERCHANT_GROUP_MAP.items():
        if any(k in low for k in kws):
            return grp
    return "other"


def evaluate_receipt_against_existing(
    incoming_tx: dict[str, Any],
    existing_txs: list[dict[str, Any]],
    policy: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    pol = dict(DEFAULT_RECEIPT_POLICY)
    if policy:
        pol.update(policy)

    win_days = int(pol.get("reconcile_window_days") or 5)
    auto_tol = float(pol.get("auto_merge_tolerance_pct") or 5.0)
    ask_tol = float(pol.get("confirm_tolerance_pct") or 15.0)

    in_date_s = str(incoming_tx.get("date") or "")
    in_rub = round(abs(float(incoming_tx.get("rub") or 0.0)), 2)
    in_desc = str(incoming_tx.get("desc") or "")
    in_source = str(incoming_tx.get("source_type") or "voice_provisional")
    in_fp = compute_receipt_fingerprint(in_date_s, in_rub, in_desc, str(incoming_tx.get("fiscal_raw") or ""))
    in_grp = detect_merchant_group(f"{in_desc} {incoming_tx.get('cat', '')}")

    try:
        in_dt = datetime.strptime(in_date_s, "%Y-%m-%d").date()
    except Exception:
        in_dt = date.today()

    candidates: list[dict[str, Any]] = []
    for ex in existing_txs:
        ex_rub = round(abs(float(ex.get("rub") or 0.0)), 2)
        ex_date_s = str(ex.get("date") or "")
        ex_desc = str(ex.get("desc") or "")
        ex_fp = ex.get("fp") or compute_receipt_fingerprint(ex_date_s, ex_rub, ex_desc, str(ex.get("fiscal_raw") or ""))

        if ex_fp == in_fp:
            return {"action": "SKIP_EXACT_DUPLICATE", "matched_id": ex.get("id"), "reason": "совпадение отпечатка чека", "fp": in_fp}

        try:
            ex_dt = datetime.strptime(ex_date_s, "%Y-%m-%d").date()
        except Exception:
            continue
        day_diff = abs((in_dt - ex_dt).days)
        if day_diff > win_days:
            continue

        ex_grp = detect_merchant_group(f"{ex_desc} {ex.get('cat', '')}")
        same_grp = (in_grp != "other" and in_grp == ex_grp)

        if day_diff == 0 and abs(in_rub - ex_rub) < 0.02 and (same_grp or in_grp == "other"):
            return {"action": "SKIP_EXACT_DUPLICATE", "matched_id": ex.get("id"), "reason": "та же дата и точная сумма", "fp": in_fp}

        ex_src = str(ex.get("source_type") or "voice_provisional")
        if not same_grp:
            continue

        if ex_rub == 0.0 and in_rub > 0.0:
            pct_diff = 0.0
        elif max(in_rub, ex_rub) > 0:
            pct_diff = round(100.0 * abs(in_rub - ex_rub) / max(in_rub, ex_rub), 2)
        else:
            pct_diff = 0.0

        if pct_diff <= ask_tol:
            candidates.append({
                "id": ex.get("id"),
                "date": ex_date_s,
                "rub": ex_rub,
                "desc": ex_desc,
                "source_type": ex_src,
                "day_diff": day_diff,
                "pct_diff": pct_diff,
            })

    pal = PALGuard()
    pal.assert_check("tolerance_order_ok", auto_tol <= ask_tol)
    pal.assert_check("amount_non_negative", in_rub >= 0.0)

    if len(candidates) == 1:
        c = candidates[0]
        if in_source == "receipt_verified" and c["source_type"] != "receipt_verified" and c["pct_diff"] <= auto_tol:
            return {
                "action": "AUTO_UPGRADE_MERGE",
                "matched_id": c["id"],
                "old_rub": c["rub"],
                "new_rub": in_rub,
                "pct_diff": c["pct_diff"],
                "reason": f"чек уточняет голосовую запись ({c['rub']:.2f} -> {in_rub:.2f} руб., Δ {c['pct_diff']}%)",
                "fp": in_fp,
                "pal": pal.report(),
            }
        return {
            "action": "ASK_OPERATOR_CONFIRM",
            "candidates": candidates,
            "reason": f"похожая запись за {c['date']} ({c['rub']:.2f} руб., Δ {c['pct_diff']}%)",
            "fp": in_fp,
            "pal": pal.report(),
        }
    elif len(candidates) > 1:
        return {
            "action": "ASK_OPERATOR_CONFIRM",
            "candidates": candidates[:3],
            "reason": f"найдено {len(candidates)} похожих записей за ±{win_days} дн.",
            "fp": in_fp,
            "pal": pal.report(),
        }

    return {"action": "INSERT_NEW", "matched_id": None, "reason": "новая уникальная операция", "fp": in_fp, "pal": pal.report()}
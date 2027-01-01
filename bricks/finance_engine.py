from __future__ import annotations

import calendar
import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from bricks.audio_ai import FatalGeminiError, call_gemini_structured, create_gemini_client
from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import load_prompt_bundle
from lego_core import (
    ensure_clickable_dates_in_md,
    BASE_DIR,
    FENCE,
    MONTHS_RU,
    PASSWORD_FILE_RE,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    _ru_stem_sig,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    log,
    lowercase_leading_word,
    norm_dedup_key,
    norm_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
FIN_STATE_PATH = HANDOFF_DIR / "finance_audit_state.json"
FIN_LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
FIN_REPORT_PATH = HANDOFF_DIR / "finance_audit_report.md"

USER_REG_START = "<!-- USER_FINANCE_REGISTRIES_START -->"
USER_REG_END = "<!-- USER_FINANCE_REGISTRIES_END -->"

INCOME_CATEGORIES = (
    "Активный заработок",
    "Пассивный и прочий доход",
)
EXPENSE_CATEGORIES = (
    "Дом и ЖКХ",
    "Повседневные траты",
    "Дети",
    "Транспорт",
    "Страхование",
    "Здоровье",
    "Кредитные обязательства и налоги",
    "Питомцы",
    "Красота и уход",
    "Развлечения и саморазвитие",
    "Подарки и благотворительность",
    "Путешествия",
    "Инвестиции",
)
BASE_NEEDS_CATS = {
    "Дом и ЖКХ",
    "Повседневные траты",
    "Дети",
    "Транспорт",
    "Страхование",
    "Здоровье",
    "Кредитные обязательства и налоги",
    "Питомцы",
}
WANTS_CATS = {
    "Красота и уход",
    "Развлечения и саморазвитие",
    "Подарки и благотворительность",
    "Путешествия",
}
INVEST_CATS = {"Инвестиции"}

FIN_DAILY_RE = re.compile(
    r"(?:\b\d[\d\s.,]{0,12}\s*(?:руб\.?|р\.|₽|тыс\.?|к\b)|[+-]\s*\d[\d\s]{2,}\s*(?:руб|р\.|₽)|"
    r"\b(?:оплат\w*|заплат\w*|выкуп\w*|куп\w*\s+за|потрат\w*|зарплат\w*|аванс\w*|преми\w*|"
    r"доход\w*|расход\w*|квитанц\w*|коммунальн\w*|нриц|рир\b|налог\w*|алимент\w*|кредит\w*|"
    r"ипотек\w*|долг\w*|вклад\w*|депозит\w*|инвест\w*|брокер\w*|дивиденд\w*|купон\w*|пособи\w*|"
    r"страховк\w*|осаго|каско|штраф\w*|заправ\w*|стоимост\w*|чек\b|перевел\w*|списан\w*|наличн\w*|касс\w*)\b)",
    flags=re.IGNORECASE,
)
FIN_NOTE_NAME_RE = re.compile(
    r"^(?:Финанс|Финансовый учет|Движение финансов|Расходы в |Бенз|Бюджет)",
    flags=re.IGNORECASE,
)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
SKIP_DAILY_SECS = ("приоритетные задачи", "задачи и планы", "корректировка плана", "невыполненн", "уведомления обработки", "контроль", "отложенные задачи", "сводка изменений", "исчерпывающий ответ")

MAX_BATCH_CHARS = 14000
MAX_BATCH_DATES = 15

DEFAULT_USER_REGISTRIES_BLOCK = f"""{USER_REG_START}
## 🏦 Активы, обязательства и страхование (заполняется владельцем для расчета Net Worth)
– ликвидная подушка (наличные и вклады, руб.): 0
– инвестиционный портфель (брокерские счета, ETF, акции, руб.): 0
– прочие активы (недвижимость, авто, руб.): 0
– остаток по кредитам и долгам (руб.): 0
– действующие полисы страхования (ОСАГО, КАСКО, жизнь, имущество): не заполнено
– налоговые вычеты к возврату в текущем году (ИИС, лечение, обучение, руб.): 0
{USER_REG_END}"""


class FinanceTx(BaseModel):
    date_str: str = Field(description="Точная дата операции строго дд.мм.гггг (не позже сегодняшней даты)")
    tx_type: Literal["income_active", "income_passive", "expense", "transfer_skip"] = Field(
        description="income_active - зарплата/аванс/премия/активный заработок; income_passive - аренда/дивиденды/проценты/пособия/подарки/возвраты; expense - любой расход или взнос в инвестиции; transfer_skip - перевод между своими счетами, справочная цена без факта оплаты или чужой долг/судебная сумма без реального движения моих денег"
    )
    category: Literal[
        "Активный заработок",
        "Пассивный и прочий доход",
        "Дом и ЖКХ",
        "Повседневные траты",
        "Дети",
        "Транспорт",
        "Страхование",
        "Здоровье",
        "Кредитные обязательства и налоги",
        "Питомцы",
        "Красота и уход",
        "Развлечения и саморазвитие",
        "Подарки и благотворительность",
        "Путешествия",
        "Инвестиции",
    ]
    amount_rub: float = Field(description="Точная сумма операции в рублях положительным числом (например 6500.0); если сумма неизвестна - 0.0")
    description: str = Field(description="Лаконичное описание операции (что оплачено/куплено/получено, где/кому) без даты и без суммы в начале")


class FinanceBatchExtraction(BaseModel):
    transactions: list[FinanceTx] = Field(
        default_factory=list,
        description="ТОЛЬКО реальные совершенные денежные операции владельца с известной суммой в рублях из переданных дат (без планируемых цен и без судебных сумм третьих лиц)",
    )


def _fmt_rub(val: float) -> str:
    return f"{round(val):,}".replace(",", " ") + " руб."


def _add_months(d: date, months: int) -> date:
    m_idx = (d.month - 1) + months
    ny = d.year + (m_idx // 12)
    nm = (m_idx % 12) + 1
    nd = min(d.day, calendar.monthrange(ny, nm)[1])
    return date(ny, nm, nd)


def _parse_user_registries(raw_text: str) -> tuple[str, dict[str, float]]:
    m = re.search(rf"{re.escape(USER_REG_START)}([\s\S]*?){re.escape(USER_REG_END)}", raw_text or "")
    block = (USER_REG_START + m.group(1) + USER_REG_END) if m else DEFAULT_USER_REGISTRIES_BLOCK

    def extract_num(needle: str) -> float:
        for ln in block.splitlines():
            if needle in ln.lower() and ":" in ln:
                rhs = ln.split(":", 1)[1]
                m_n = re.search(r"(\d[\d\s.,]*)", rhs)
                if m_n:
                    try:
                        return float(m_n.group(1).replace(" ", "").replace(",", "."))
                    except ValueError:
                        return 0.0
        return 0.0

    vals = {
        "liquid_reserve": extract_num("ликвидная подушка"),
        "invest_portfolio": extract_num("инвестиционный портфель"),
        "other_assets": extract_num("прочие активы"),
        "total_debt": extract_num("остаток по кредитам"),
        "tax_deduction": extract_num("налоговые вычеты"),
    }
    return block, vals


def _load_fin_cache(reset_cache: bool, cutoff: date, date_fmt: str) -> dict:
    empty = {"schema_version": 1, "batches": {}}
    if reset_cache or not FIN_STATE_PATH.exists():
        return empty
    try:
        raw = FIN_STATE_PATH.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return empty
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("batches"), dict):
            return empty
        clean_b: dict = {}
        for bh, txs in data["batches"].items():
            if not isinstance(txs, list):
                continue
            if any((d := parse_note_date(str((t or {}).get("date_str") or ""), date_fmt)) is not None and d > cutoff for t in txs):
                continue
            clean_b[bh] = txs
        return {"schema_version": 1, "batches": clean_b}
    except (OSError, json.JSONDecodeError, ValueError):
        backup_file(FIN_STATE_PATH, tag="fin_cache_corrupt")
    return empty


def _save_fin_cache(cache: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(FIN_STATE_PATH, json.dumps(cache, ensure_ascii=False, indent=2) + "\n")


def _collect_daily_finance_excerpts(
    vindex: FullVaultIndex,
    cutoff: date,
    since: date | None = None,
) -> tuple[dict[date, list[str]], int]:
    excerpts: dict[date, list[str]] = {}
    skipped_future = 0

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > cutoff:
            skipped_future += 1
            continue
        if since is not None and day < since:
            continue
        if not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = redact_passwords_only(body)
        lines = body.splitlines()
        in_fence = False
        skip_sec = False
        hits: list[str] = []
        seen: set[str] = set()

        for ln in lines:
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                h_low = hm.group(2).lower()
                skip_sec = any(k in h_low for k in SKIP_DAILY_SECS)
                continue
            # FIN_ENGINE_GUARD_V2: разрешаем выполненные [x] оплаты в секциях задач и отсекаем эхо автодайджестов
            if not ln.strip():
                continue
            s = ln.strip()
            if re.search(r"(?:итог\s+месяца|подушка\s+4\s+мес|финансы\s+за\s+день|баланс\s+дня|\{ name:)", s, re.I):
                continue
            is_done_payment = bool(re.match(r"^[-*–•]\s+\[[xX]\]", s) and re.search(r"оплат|заплат|купил|выкуп|передал|перевел", s, re.I))
            if skip_sec and not is_done_payment:
                continue
            if FIN_DAILY_RE.search(s):
                dk = norm_dedup_key(s)
                if dk and dk not in seen:
                    seen.add(dk)
                    hits.append(s[:320])
        if hits:
            excerpts[day] = hits

    # Дополнительно собираем датированные строки из существующих финансовых заметок (Коммунальные платежи, Бенз, Расходы в ...)
    date_line_re = re.compile(r"(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|\b(\d{2}\.\d{2}\.\d{4})\b)")
    for _, md in vindex.regular_notes:
        if PASSWORD_FILE_RE.search(md.stem) or not FIN_NOTE_NAME_RE.search(md.stem):
            continue
        if norm_key(md.stem) == "финансовый учет":
            continue
        try:
            raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        body = redact_passwords_only(split_frontmatter(raw)[1])
        in_fence = False
        for ln in body.splitlines():
            if FIN_SUMMARY_SKIP_MARKER in ln:
                continue
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence or not ln.strip():
                continue
            m_d = date_line_re.search(ln)
            if not m_d:
                continue
            d_str = m_d.group(1) or m_d.group(2)
            dt = parse_note_date(d_str, "%d.%m.%Y")
            if dt is None or dt > cutoff or (since is not None and dt < since):
                continue
            if FIN_DAILY_RE.search(ln) or re.search(r"\d{2,}", ln):
                entry = f"[{md.stem}] {ln.strip()[:280]}"
                bucket = excerpts.setdefault(dt, [])
                dk = norm_dedup_key(ln)
                if dk and not any(norm_dedup_key(x) == dk for x in bucket):
                    bucket.append(entry)

    return excerpts, skipped_future


def deduplicate_transactions(raw_txs: list[dict], cutoff: date, date_fmt: str = "%d.%m.%Y") -> list[dict]:
    kept: list[dict] = []
    for t in raw_txs:
        tx_type = str(t.get("tx_type") or "").strip()
        if tx_type not in ("income_active", "income_passive", "expense"):
            continue
        try:
            amt = round(float(t.get("amount_rub") or 0.0), 2)
        except (TypeError, ValueError):
            continue
        if amt <= 0 or amt > 500_000_000:
            continue
        d_raw = str(t.get("date_str") or "").strip()
        dt = parse_note_date(d_raw, date_fmt)
        if dt is None or dt > cutoff:
            continue
        cat = str(t.get("category") or "").strip()
        if tx_type == "income_active":
            cat = "Активный заработок"
        elif tx_type == "income_passive":
            cat = "Пассивный и прочий доход"
        elif cat not in EXPENSE_CATEGORIES:
            cat = "Повседневные траты"
        desc = lowercase_leading_word(enforce_lowercase_after_colon(clean_typography(str(t.get("description") or "").strip())))
        if not desc:
            continue

        cand_stems = {st for st in _ru_stem_sig(desc) if len(st) >= 4}
        is_dup = False
        for idx, prev in enumerate(kept):
            if prev["date_iso"] == dt.isoformat() and prev["tx_type"] == tx_type and abs(prev["amount_rub"] - amt) < 1.0:
                if norm_dedup_key(prev["description"]) == norm_dedup_key(desc):
                    is_dup = True
                    break
                p_stems = {st for st in _ru_stem_sig(prev["description"]) if len(st) >= 4}
                if cand_stems and p_stems and (len(cand_stems & p_stems) / min(len(cand_stems), len(p_stems))) >= 0.55:
                    if len(desc) > len(prev["description"]):
                        kept[idx]["description"] = desc
                    is_dup = True
                    break
        if not is_dup:
            kept.append(
                {
                    "date_iso": dt.isoformat(),
                    "date_str": dt.strftime(date_fmt),
                    "year": dt.year,
                    "month": dt.month,
                    "tx_type": tx_type,
                    "category": cat,
                    "amount_rub": amt,
                    "description": desc,
                }
            )
    kept.sort(key=lambda x: (x["date_iso"], x["amount_rub"]), reverse=True)
    return kept


def compute_finance_analytics(
    txs: list[dict],
    user_vals: dict[str, float],
    ref_date: date, cfg: Config | None = None, vindex: FullVaultIndex | None = None) -> dict:
    # FIN_ENGINE_PENSION_HOOK_V1: автоучет ежемесячной военной пенсии (70 000 руб./мес., Почта РФ) без двойного счета
    try:
        from bricks.finance_periods_and_debts import ensure_monthly_pension_in_txs
        txs = ensure_monthly_pension_in_txs(txs, ref_date=ref_date)
    except Exception as _ps_exc:
        log.warning("[FINANCE] Ошибка автоучета пенсии: %s", _ps_exc)
    by_month: dict[tuple[int, int], dict] = {}
    for t in txs:
        mk = (int(t["year"]), int(t["month"]))
        m = by_month.setdefault(
            mk,
            {
                "income_active": 0.0,
                "income_passive": 0.0,
                "expenses_by_cat": {c: 0.0 for c in EXPENSE_CATEGORIES},
                "tx_count": 0,
            },
        )
        m["tx_count"] += 1
        if t["tx_type"] == "income_active":
            m["income_active"] += t["amount_rub"]
        elif t["tx_type"] == "income_passive":
            m["income_passive"] += t["amount_rub"]
        else:
            m["expenses_by_cat"][t["category"]] = m["expenses_by_cat"].get(t["category"], 0.0) + t["amount_rub"]

    # Сводка за текущий год и текущий месяц
    cur_y, cur_m = ref_date.year, ref_date.month
    year_inc_act = sum(v["income_active"] for (y, _), v in by_month.items() if y == cur_y)
    year_inc_pas = sum(v["income_passive"] for (y, _), v in by_month.items() if y == cur_y)
    year_inc_tot = year_inc_act + year_inc_pas
    year_exp_by_cat = {
        c: sum(v["expenses_by_cat"].get(c, 0.0) for (y, _), v in by_month.items() if y == cur_y)
        for c in EXPENSE_CATEGORIES
    }
    year_exp_tot = sum(year_exp_by_cat.values())
    year_base = sum(year_exp_by_cat[c] for c in BASE_NEEDS_CATS)
    year_wants = sum(year_exp_by_cat[c] for c in WANTS_CATS)
    year_invest = sum(year_exp_by_cat[c] for c in INVEST_CATS)
    year_ops = year_base + year_wants
    year_net_savings = year_inc_tot - year_ops
    credit_load_pct = round((year_exp_by_cat["Кредитные обязательства и налоги"] / year_inc_tot) * 100, 1) if year_inc_tot > 0 else 0.0

    # Среднемесячные расходы по последним до 6 активным месяцам (для точной подушки безопасности и SMART-целей)
    sorted_months = sorted(by_month.keys(), reverse=True)
    active_exp_months = [
        mk for mk in sorted_months
        if sum(by_month[mk]["expenses_by_cat"][c] for c in (BASE_NEEDS_CATS | WANTS_CATS)) > 0
    ]
    # FULL_MONTHS_AVG_V2: исключаем незавершенный текущий месяц (до 28 числа) из базы 6-месячного среднего
    cur_mk = ref_date.strftime("%Y-%m")
    completed_exp_months = [mk for mk in active_exp_months if not (mk == cur_mk and ref_date.day < 28)]
    sample_months = (completed_exp_months or active_exp_months)[:6]
    n_m = len(sample_months)
    if n_m > 0:
        avg_base_m = sum(sum(by_month[mk]["expenses_by_cat"][c] for c in BASE_NEEDS_CATS) for mk in sample_months) / n_m
        avg_wants_m = sum(sum(by_month[mk]["expenses_by_cat"][c] for c in WANTS_CATS) for mk in sample_months) / n_m
        avg_ops_m = avg_base_m + avg_wants_m
        avg_inc_m = sum(by_month[mk]["income_active"] + by_month[mk]["income_passive"] for mk in sample_months) / n_m
    else:
        avg_base_m = avg_wants_m = avg_ops_m = avg_inc_m = 0.0

    emergency_1m = round(avg_ops_m)
    cushion_4m = round(avg_ops_m * 4)
    cushion_6m = round(avg_ops_m * 6)
    base_cushion_4m = round(avg_base_m * 4)

    liquid_res = user_vals.get("liquid_reserve", 0.0)
    total_assets = liquid_res + user_vals.get("invest_portfolio", 0.0) + user_vals.get("other_assets", 0.0)
    total_debt = user_vals.get("total_debt", 0.0)
    net_worth = total_assets - total_debt
    cushion_months_covered = round(liquid_res / avg_ops_m, 1) if avg_ops_m > 0 else 0.0

    # Правило 50/30/20 (по текущему году, база = доход если доход >= расход, иначе общие траты)
    denom_503020 = year_inc_tot if year_inc_tot >= year_exp_tot and year_inc_tot > 0 else max(year_exp_tot, 1.0)
    pct_base = round((year_base / denom_503020) * 100, 1)
    pct_wants = round((year_wants / denom_503020) * 100, 1)
    eff_savings = year_invest + max(0.0, year_inc_tot - year_exp_tot)
    pct_save = round((eff_savings / denom_503020) * 100, 1)

    # Черные дыры (топ-3 неинвестиционные категории расходов в текущем году)
    top_leaks = sorted(
        ((c, v) for c, v in year_exp_by_cat.items() if c != "Инвестиции" and v > 0),
        key=lambda x: x[1],
        reverse=True,
    )[:3]

    # Динамические цели SMART на основе фактических категорий расходов
    monthly_save_plan = max(round(avg_inc_m * 0.20), round(avg_wants_m * 0.25), 10000) if (avg_inc_m > 0 or avg_ops_m > 0) else 0
    gap_1m = max(0.0, emergency_1m - liquid_res)
    gap_4m = max(0.0, cushion_4m - liquid_res)
    gap_6m = max(0.0, cushion_6m - liquid_res)
    m_to_1m = max(1, int((gap_1m + monthly_save_plan - 1) // monthly_save_plan)) if (gap_1m > 0 and monthly_save_plan > 0) else 0
    m_to_4m = max(1, int((gap_4m + monthly_save_plan - 1) // monthly_save_plan)) if (gap_4m > 0 and monthly_save_plan > 0) else 0
    m_to_6m = max(1, int((gap_6m + monthly_save_plan - 1) // monthly_save_plan)) if (gap_6m > 0 and monthly_save_plan > 0) else 0

    smart_goals: list[str] = []
    if emergency_1m > 0:
        if gap_1m > 0:
            smart_goals.append(
                f"Форс-мажорный фонд (1 месяц трат): накопить {_fmt_rub(emergency_1m)} "
                f"(осталось {_fmt_rub(gap_1m)}) при взносе {_fmt_rub(monthly_save_plan)}/мес. к [[{_add_months(ref_date, m_to_1m).strftime('%d.%m.%Y')}]]"
            )
        else:
            smart_goals.append(f"Форс-мажорный фонд (1 месяц трат = {_fmt_rub(emergency_1m)}): сформирован полностью")

        if gap_4m > 0:
            smart_goals.append(
                f"Подушка безопасности (4 месяца трат): накопить {_fmt_rub(cushion_4m)} "
                f"(базовый минимум выживания: {_fmt_rub(base_cushion_4m)}, осталось {_fmt_rub(gap_4m)}) "
                f"при взносе {_fmt_rub(monthly_save_plan)}/мес. к [[{_add_months(ref_date, m_to_4m).strftime('%d.%m.%Y')}]]"
            )
        else:
            smart_goals.append(f"Подушка безопасности (4 месяца = {_fmt_rub(cushion_4m)}): достигнута")

        if gap_6m > 0:
            smart_goals.append(
                f"Усиленный резерв (6 месяцев трат): довести до {_fmt_rub(cushion_6m)} "
                f"(осталось {_fmt_rub(gap_6m)}) к [[{_add_months(ref_date, m_to_6m).strftime('%d.%m.%Y')}]]"
            )

    if top_leaks:
        top_cat, top_val = top_leaks[0]
        save_15 = round((top_val / max(1, n_m)) * 0.15)
        smart_goals.append(
            f"Оптимизация крупнейшей статьи «{top_cat}»: снизить среднемесячные траты на 15% "
            f"(экономия около {_fmt_rub(save_15)}/мес. или {_fmt_rub(save_15 * 12)}/год) и направить разницу в подушку/инвестиции"
        )

    if avg_inc_m > 0:
        smart_goals.append(
            f"Инвестиционная дисциплина (правило 20%): направлять минимум {_fmt_rub(avg_inc_m * 0.20)}/мес. "
            f"в резервы и активы (текущий факт года: {pct_save}%)"
        )

    # Недельный срез (текущая календарная неделя пн..вс относительно ref_date)
    mon = ref_date - timedelta(days=ref_date.weekday())
    sun = mon + timedelta(days=6)
    week_txs = [t for t in txs if mon.isoformat() <= t["date_iso"] <= sun.isoformat()]
    week_inc = sum(t["amount_rub"] for t in week_txs if t["tx_type"] != "expense")
    week_exp_by_cat = {c: 0.0 for c in EXPENSE_CATEGORIES}
    for t in week_txs:
        if t["tx_type"] == "expense":
            week_exp_by_cat[t["category"]] += t["amount_rub"]
    week_exp_tot = sum(week_exp_by_cat.values())

    cur_month_data = by_month.get((cur_y, cur_m)) or {
        "income_active": 0.0,
        "income_passive": 0.0,
        "expenses_by_cat": {c: 0.0 for c in EXPENSE_CATEGORIES},
        "tx_count": 0,
    }

    # Пересчет финансовых обязательств: единая сумма физлицам из [[долг]] + действующие открытые ИП ФССП; кредитная нагрузка = 0%
    _ob_info = {}
    if cfg is not None and vindex is not None:
        try:
            from bricks.finance_periods_and_debts import compute_obligations_summary
            _ob_info = compute_obligations_summary(cfg, vindex)
        except Exception as _ob_exc:
            log.warning("[FINANCE] Ошибка расчета обязательств: %s", _ob_exc)
    personal_debts_rub = float(_ob_info.get("personal_debts_rub", 0.0))
    fssp_obligations_rub = float(_ob_info.get("fssp_obligations_rub", 0.0))
    if _ob_info:
        total_debt = float(_ob_info.get("total_obligations_rub", total_debt))
    net_worth = total_assets - total_debt
    credit_load_pct = 0.0
    return {
        "ref_date": ref_date.strftime("%d.%m.%Y"),
        "year": cur_y,
        "month": cur_m,
        "months_sampled": n_m,
        "by_month": by_month,
        "year_inc_act": year_inc_act,
        "year_inc_pas": year_inc_pas,
        "year_inc_tot": year_inc_tot,
        "year_exp_by_cat": year_exp_by_cat,
        "year_exp_tot": year_exp_tot,
        "year_base": year_base,
        "year_wants": year_wants,
        "year_invest": year_invest,
        "year_ops": year_ops,
        "year_net_savings": year_net_savings,
        "credit_load_pct": credit_load_pct,
        "pct_base": pct_base,
        "pct_wants": pct_wants,
        "pct_save": pct_save,
        "avg_base_m": avg_base_m,
        "avg_wants_m": avg_wants_m,
        "avg_ops_m": avg_ops_m,
        "avg_inc_m": avg_inc_m,
        "emergency_1m": emergency_1m,
        "cushion_4m": cushion_4m,
        "cushion_6m": cushion_6m,
        "base_cushion_4m": base_cushion_4m,
        "liquid_reserve": liquid_res,
        "total_assets": total_assets,
        "total_debt": total_debt,
        "personal_debts_rub": personal_debts_rub,
        "fssp_obligations_rub": fssp_obligations_rub,
        "personal_source": _ob_info.get("personal_source", "массив [[долг]]"),
        "fssp_source": _ob_info.get("fssp_source", "действующие ИП [[ФССП]]"),
        "net_worth": net_worth,
        "cushion_months_covered": cushion_months_covered,
        "top_leaks": top_leaks,
        "smart_goals": smart_goals,
        "week_span": f"{mon.strftime('%d.%m.%Y')} - {sun.strftime('%d.%m.%Y')}",
        "week_txs": week_txs,
        "week_inc": week_inc,
        "week_exp_tot": week_exp_tot,
        "week_exp_by_cat": week_exp_by_cat,
        "cur_month": cur_month_data,
    }


def render_finance_note(txs: list[dict], analytics: dict, user_reg_block: str) -> str:
    cur_y = analytics["year"]
    lines: list[str] = [
        "---",
        "tags:",
        "  - finance",
        "  - family-budget",
        "  - lego-system",
        f"updated: {analytics['ref_date']}",
        "---",
        "",
        "🧭 [[Цели на 55 лет]] -> [[Финансы]] -> [[Финансовый учет]]",
        "",
        f"# Годовой семейный бюджет и финансовый учет ({cur_y})",
        "",
        "## 📊 Аналитический дашборд (Сводка)",
        f"– актуальность расчетов: [[{analytics['ref_date']}]] (база средних: {analytics['months_sampled']} активных мес., операций всего: {len(txs)})",
        f"– доходы за {cur_y} год: {_fmt_rub(analytics['year_inc_tot'])} (активный заработок: {_fmt_rub(analytics['year_inc_act'])}, пассивный и прочий: {_fmt_rub(analytics['year_inc_pas'])})",
        f"– расходы за {cur_y} год: {_fmt_rub(analytics['year_exp_tot'])} (базовые нужды: {_fmt_rub(analytics['year_base'])}, гибкие расходы: {_fmt_rub(analytics['year_wants'])}, инвестиции: {_fmt_rub(analytics['year_invest'])})",
        f"– чистые сбережения за {cur_y} год (доходы минус операционные траты): {_fmt_rub(analytics['year_net_savings'])}",
        f"– баланс чистых активов (Net Worth): {_fmt_rub(analytics['net_worth'])} (активы: {_fmt_rub(analytics['total_assets'])}, финансовые обязательства: {_fmt_rub(analytics['total_debt'])})",
        f"– финансовые обязательства (расшифровка): долги физическим лицам по [[долг]] {_fmt_rub(analytics.get('personal_debts_rub', 0.0))} + действующие ИП [[ФССП]] (банки/юрлица) {_fmt_rub(analytics.get('fssp_obligations_rub', 0.0))} ({analytics.get('fssp_source', 'ФССП')})",
        f"– коэффициент кредитной нагрузки: {analytics['credit_load_pct']}% (действующих банковских кредитов нет)",
        f"– правило 50/30/20 (факт года): базовые нужды {analytics['pct_base']}% (цель 50%) | гибкие траты {analytics['pct_wants']}% (цель 30%) | накопления и инвестиции {analytics['pct_save']}% (цель 20%)",
        "",
        "## 🛡️ Целевой размер подушки безопасности и цели SMART",
        f"– среднемесячные операционные расходы: {_fmt_rub(analytics['avg_ops_m'])} (в том числе базовые нужды: {_fmt_rub(analytics['avg_base_m'])}, гибкие траты: {_fmt_rub(analytics['avg_wants_m'])})",
        f"– форс-мажорный фонд (1 месяц трат): {_fmt_rub(analytics['emergency_1m'])}",
        f"– целевая подушка безопасности (4 месяца трат): {_fmt_rub(analytics['cushion_4m'])} (минимум по базовым нуждам: {_fmt_rub(analytics['base_cushion_4m'])})",
        f"– усиленная подушка безопасности (6 месяцев трат): {_fmt_rub(analytics['cushion_6m'])}",
        f"– текущее покрытие ликвидным резервом: {analytics['cushion_months_covered']} мес. ({_fmt_rub(analytics['liquid_reserve'])})",
        "– цели SMART:",
    ]
    for sg in analytics["smart_goals"]:
        lines.append(f"  – {sg}")
    if analytics["top_leaks"]:
        lines.append("– анализ «черных дыр» (топ-3 статьи расходов года):")
        for cat, val in analytics["top_leaks"]:
            lines.append(f"  – {cat}: {_fmt_rub(val)}")

    lines.extend(["", "## 📅 Сводка по месяцам и 13 категориям расходов"])
    for (y, m_num) in sorted(analytics["by_month"].keys(), reverse=True):
        md = analytics["by_month"][(y, m_num)]
        inc_t = md["income_active"] + md["income_passive"]
        exp_t = sum(md["expenses_by_cat"].values())
        m_name = MONTHS_RU.get(m_num, str(m_num)).capitalize()
        lines.append(f"### {m_name} {y}")
        lines.append(f"– доходы: {_fmt_rub(inc_t)} (активный: {_fmt_rub(md['income_active'])}, пассивный: {_fmt_rub(md['income_passive'])})")
        lines.append(f"– расходы всего: {_fmt_rub(exp_t)} | баланс месяца: {_fmt_rub(inc_t - exp_t)}")
        non_zero = [(c, md["expenses_by_cat"][c]) for c in EXPENSE_CATEGORIES if md["expenses_by_cat"].get(c, 0.0) > 0]
        for c, v in sorted(non_zero, key=lambda x: x[1], reverse=True):
            lines.append(f"  – {c}: {_fmt_rub(v)}")

    lines.extend(["", user_reg_block.strip(), "", "## 🗂️ Реестр операций по датам (Год -> Месяц -> Дата)"])
    grouped: dict[int, dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for t in txs:
        grouped[int(t["year"])][int(t["month"])].append(t)

    for y in sorted(grouped.keys(), reverse=True):
        lines.append(str(y))
        for m_num in sorted(grouped[y].keys(), reverse=True):
            lines.append(f"\t{MONTHS_RU.get(m_num, '').capitalize()}")
            m_txs = sorted(grouped[y][m_num], key=lambda x: (x["date_iso"], x["amount_rub"]), reverse=True)
            for t in m_txs:
                sign = "+" if t["tx_type"] != "expense" else "-"
                lines.append(f"\t\t[[{t['date_str']}]] {sign}{_fmt_rub(t['amount_rub'])} | {t['category']}: {t['description']}")

    return "\n".join(lines).rstrip() + "\n"


def format_finance_telegram_summary(analytics: dict) -> str:
    w_lines = [
        f"💰 Финансовый отчет за неделю ({analytics['week_span']}):",
        f"– доходы недели: {_fmt_rub(analytics['week_inc'])} | расходы недели: {_fmt_rub(analytics['week_exp_tot'])}",
    ]
    w_cats = [(c, v) for c, v in analytics["week_exp_by_cat"].items() if v > 0]
    if w_cats:
        for c, v in sorted(w_cats, key=lambda x: x[1], reverse=True):
            w_lines.append(f"  – {c}: {_fmt_rub(v)}")
    else:
        w_lines.append("  – расходов с указанными суммами за неделю не зафиксировано")

    cm = analytics["cur_month"]
    cm_inc = cm["income_active"] + cm["income_passive"]
    cm_exp = sum(cm["expenses_by_cat"].values())
    m_ru = MONTHS_RU.get(analytics["month"], "")
    w_lines.extend(
        [
            "",
            f"📊 Нарастающий итог ({m_ru} {analytics['year']} / год):",
            f"– месяц: доходы {_fmt_rub(cm_inc)}, расходы {_fmt_rub(cm_exp)}",
            f"– правило 50/30/20 (год): база {analytics['pct_base']}% | гибкие {analytics['pct_wants']}% | накопления {analytics['pct_save']}%",
            f"– кредитная нагрузка: {analytics['credit_load_pct']}% | чистые активы: {_fmt_rub(analytics['net_worth'])}",
            f"– целевая подушка (4 мес. / 6 мес.): {_fmt_rub(analytics['cushion_4m'])} / {_fmt_rub(analytics['cushion_6m'])} (форс-мажор 1 мес.: {_fmt_rub(analytics['emergency_1m'])})",
        ]
    )
    if analytics["top_leaks"]:
        leaks_s = ", ".join(f"{c} ({_fmt_rub(v)})" for c, v in analytics["top_leaks"])
        w_lines.append(f"– «черные дыры» года: {leaks_s}")
    if analytics["smart_goals"]:
        w_lines.append("– фокус SMART:")
        for sg in analytics["smart_goals"][:3]:
            w_lines.append(f"  – {sg}")
    return "\n".join(w_lines)


def _resolve_finance_note_path(cfg: Config, vindex: FullVaultIndex) -> Path:
    found = vindex.find_note("Финансовый учет")
    if found and found.exists():
        return found
    return cfg.vault_root / "Обучение" / "На обработку" / "Финансовый учет.md"


def run_finance_audit(
    cfg: Config,
    vindex: FullVaultIndex,
    apply: bool = False,
    since: date | None = None,
    reset_cache: bool = False,
    until: date | None = None,
) -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today()
    cutoff = min(until, today) if until is not None else today
    cutoff_str = cutoff.strftime(cfg.date_format)

    excerpts, skipped_future = _collect_daily_finance_excerpts(vindex, cutoff=cutoff, since=since)
    all_dates = sorted(excerpts.keys())
    print(
        f"[FINANCE] Отсечка: <= {cutoff_str} (будущих дневников проигнорировано: {skipped_future}) | дат с финансовыми записями: {len(all_dates)}",
        flush=True,
    )

    batches: list[tuple[list[date], str]] = []
    cur_d: list[date] = []
    cur_c: list[str] = []
    cur_l = 0
    for d in all_dates:
        d_str = d.strftime(cfg.date_format)
        blk = f"=== {d_str} ===\n" + "\n".join(f"- {u}" for u in excerpts[d])
        if cur_c and (cur_l + len(blk) > MAX_BATCH_CHARS or len(cur_d) >= MAX_BATCH_DATES):
            batches.append((cur_d, "\n\n".join(cur_c)))
            cur_d, cur_c, cur_l = [], [], 0
        cur_d.append(d)
        cur_c.append(blk)
        cur_l += len(blk)
    if cur_c:
        batches.append((cur_d, "\n\n".join(cur_c)))

    cache = _load_fin_cache(reset_cache=reset_cache, cutoff=cutoff, date_fmt=cfg.date_format)
    sys_prompt = f"""
Ты - точный финансовый контролер личного бюджета владельца (стратегия «Годовой семейный бюджет», 2 статьи доходов + 13 статей расходов).
Извлеки из переданных заметок (строго по датам не позже {cutoff_str}) ТОЛЬКО реально совершенные денежные операции владельца с известной суммой в рублях.
Строгие правила JSON FinanceBatchExtraction:
1. КАТЕГОРИЧЕСКИ ИГНОРИРУЙ (tx_type="transfer_skip") судебные требования третьих лиц, ориентировочные сметы без факта оплаты, переводы между своими счетами и цели вида «компания на $1 млрд».
2. Расходы строго классифицируй в одну из 13 категорий: Дом и ЖКХ, Повседневные траты, Дети, Транспорт, Страхование, Здоровье, Кредитные обязательства и налоги, Питомцы, Красота и уход, Развлечения и саморазвитие, Подарки и благотворительность, Путешествия, Инвестиции.
3. Доходы строго в: Активный заработок (tx_type="income_active") или Пассивный и прочий доход (tx_type="income_passive").
4. Даты строго дд.мм.гггг и не позже {cutoff_str}. Сумма строго положительным числом в рублях. Без длинного тире и двойных двоеточий.
""".strip()

    gemini = create_gemini_client(cfg)
    raw_txs: list[dict] = []
    cached_hits = 0
    had_errors = False

    for b_idx, (b_dates, b_text) in enumerate(batches, start=1):
        b_hash = hashlib.sha256(b_text.encode("utf-8")).hexdigest()[:16]
        d_from, d_to = b_dates[0].strftime(cfg.date_format), b_dates[-1].strftime(cfg.date_format)
        if b_hash in cache["batches"]:
            recs = cache["batches"][b_hash]
            cached_hits += 1
            print(f"  [ФИН-ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} ({len(b_dates)} дн.) [кэш: {len(recs)} опер.]", flush=True)
        else:
            print(f"  [ФИН-ПАКЕТ {b_idx}/{len(batches)}] {d_from} -> {d_to} ({len(b_dates)} дн.) -> анализ Gemini...", flush=True)
            try:
                out = call_gemini_structured(
                    gemini,
                    cfg,
                    sys_prompt,
                    [f"Извлеки реальные доходы и расходы за период {d_from} - {d_to} (не позже {cutoff_str}):\n\n{b_text}"],
                    FinanceBatchExtraction,
                )
            except FatalGeminiError:
                raise
            except Exception as exc:
                had_errors = True
                log.error("[FINANCE] Ошибка пакета %d (%s - %s): %s", b_idx, d_from, d_to, exc)
                print(f"  [ОШИБКА] Пакет {b_idx} не обработан (кэш предыдущих пакетов сохранен): {exc}", flush=True)
                break
            recs = [t.model_dump() for t in out.transactions]
            cache["batches"][b_hash] = recs
            _save_fin_cache(cache)
            print(f"    -> извлечено {len(recs)} операций", flush=True)
        raw_txs.extend(recs)

    if had_errors:
        return {"had_errors": True, "batches_total": len(batches), "cached_hits": cached_hits}

    clean_txs = deduplicate_transactions(raw_txs, cutoff=cutoff, date_fmt=cfg.date_format)
    # FIN_GUARD_FULL_MERGE_V2: сохраняем локальные оплаты и применяем config/finance_exclusions.json + строгую дедупликацию
    try:
        from bricks.finance_guard import collect_missing_local_txs, deduplicate_ledger_strict
        _loc_txs = collect_missing_local_txs(cfg, vindex, clean_txs, lookback_days=14)
        clean_txs, _fg_rem = deduplicate_ledger_strict(clean_txs + _loc_txs)
        if _loc_txs or _fg_rem:
            log.info('[FINANCE] finance_guard: локально +%d, отфильтровано дублей/исключений -%d.', len(_loc_txs), len(_fg_rem))
    except Exception:
        pass
    atomic_write_text(FIN_LEDGER_PATH, json.dumps({"updated": cutoff_str, "transactions": clean_txs}, ensure_ascii=False, indent=2) + "\n")

    fin_note_path = _resolve_finance_note_path(cfg, vindex)
    existing_raw = fin_note_path.read_text(encoding="utf-8-sig", errors="ignore") if fin_note_path.exists() else ""
    user_reg_block, user_vals = _parse_user_registries(existing_raw)

    analytics = compute_finance_analytics(clean_txs, user_vals, ref_date=cutoff)
    note_md = render_finance_note(clean_txs, analytics, user_reg_block)

    if apply:
        upsert_finance_dashboard(cfg, vindex, clean_txs, analytics, user_reg_block)
        m_sync = sync_monthly_catalog_with_autocreate(cfg, vindex, ref_date=cutoff)
        log.info(
            "[FINANCE] Неразрушающий аудит завершён (операций: %d, подушка 4 мес.: %s, создано мес. файлов: %d, строк в мес.: +%d, Зарплата ПЗГО: +%d)",
            len(clean_txs), _fmt_rub(analytics["cushion_4m"]), len(m_sync.get("created_monthly_files") or []),
            m_sync.get("monthly_rows_added", 0), m_sync.get("salary_added", 0),
        )

    tg_summary = format_finance_telegram_summary(analytics)
    atomic_write_text(FIN_REPORT_PATH, tg_summary + "\n")
    print(f"[FINANCE] Операций в реестре: {len(clean_txs)} | файл: {fin_note_path}", flush=True)
    print(tg_summary, flush=True)

    return {
        "had_errors": False,
        "tx_count": len(clean_txs),
        "note_path": str(fin_note_path),
        "analytics": analytics,
        "telegram_summary": tg_summary,
    }

MONTHS_PREP_RU = {
    "январе": 1, "феврале": 2, "марте": 3, "апреле": 4, "мае": 5, "июне": 6,
    "июле": 7, "августе": 8, "сентябре": 9, "октябре": 10, "ноябре": 11, "декабре": 12,
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}
MONTHLY_MOVEMENT_RE = re.compile(
    r"(?:движени[ея]\s+(?:средств|финансов)|расходы)\s+в\s+([а-яА-ЯёЁ]+)\s+(20\d{2})",
    flags=re.IGNORECASE,
)
PZGO_SALARY_RE = re.compile(r"пзго|зарплат|аванс|отпускн|преми|касс", flags=re.IGNORECASE)


# FINANCE_DEBTS_AND_CLICKABLE_DATES_V1: обязательства из [[долг]] + действующие ФССП, 0% кредитной нагрузки, кликабельные даты, защита от двойного счета итогов
FIN_SUMMARY_SKIP_MARKER = "📊 Итог за "

def _tx_already_in_text(body: str, date_str: str, amount_rub: float) -> bool:
    amt_int = str(round(amount_rub))
    amt_sp = f"{round(amount_rub):,}".replace(",", " ")
    for ln in body.splitlines():
        if FIN_SUMMARY_SKIP_MARKER in ln:
            continue
        if date_str in ln and (amt_int in ln.replace(" ", "") or amt_sp in ln):
            return True
    return False


DISPLAY_CATEGORY_MAP = {
    "Транспорт": "[[машин|машина]]",
}


def _link_fin_fragment(text: str, vindex: FullVaultIndex | None, linker: EntityLinker | None, proper_nouns: set[str] | None) -> str:
    s = clean_typography(text).strip()
    if not s:
        return s
    if linker is not None:
        s = linker.link_text(s)
    s = auto_link_dates(s)
    if vindex is not None:
        s = vindex.reconcile_wikilinks(s)
    return enforce_lowercase_after_colon(s, extra_proper=proper_nouns)


def _format_movement_line(
    t: dict,
    vindex: FullVaultIndex | None = None,
    linker: EntityLinker | None = None,
    proper_nouns: set[str] | None = None,
) -> str:
    sign = "+" if t.get("tx_type") != "expense" else "-"
    raw_cat = str(t.get("category") or "").strip()
    disp_cat = DISPLAY_CATEGORY_MAP.get(raw_cat, raw_cat)
    linked_cat = _link_fin_fragment(disp_cat, vindex, linker, proper_nouns)
    linked_desc = _link_fin_fragment(str(t.get("description") or ""), vindex, linker, proper_nouns)
    return f"[[{t['date_str']}]] {sign}{_fmt_rub(float(t.get('amount_rub') or 0.0))} - {linked_cat}: {linked_desc}"


def sync_existing_monthly_and_salary_notes(cfg: Config, vindex: FullVaultIndex) -> dict:
    """Неразрушающе дописывает недостающие операции из finance_ledger.json в существующие заметки/подразделы «Движение средств в ...» и «Зарплата на ПЗГО»."""
    if not FIN_LEDGER_PATH.exists():
        return {"salary_added": 0, "monthly_notes_updated": 0, "monthly_rows_added": 0}
    data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
    txs = list(data.get("transactions") or [])
    if not txs:
        return {"salary_added": 0, "monthly_notes_updated": 0, "monthly_rows_added": 0}

    prompts = load_prompt_bundle(cfg, vindex)
    if prompts.link_blacklist:
        vindex.apply_blacklist(prompts.link_blacklist)
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None
    proper_nouns = prompts.proper_nouns

    salary_added = 0
    monthly_notes_updated = 0
    monthly_rows_added = 0

    # FINANCE_UNIFIED_ENGINE_V2: единая запись через bricks/unified_storage.py (0 запросов Gemini, без риска NameError)
    from bricks.unified_storage import write_to_storage as _unified_write_storage
    from lego_core import parse_note_date as _fin_parse_note_date

    # 1. Весь доход по ПЗГО -> Зарплата на ПЗГО.md (строго в эталонном формате 'В <месяце> <год> насчитано...')
    sal_path = vindex.find_note("Зарплата на ПЗГО")
    if sal_path and sal_path.exists():
        sal_txs = [
            t for t in txs
            if t.get("tx_type") == "income_active"
            and PZGO_SALARY_RE.search(str(t.get("description") or ""))
        ]
        for t in sorted(sal_txs, key=lambda x: x["date_iso"]):
            d_str = str(t.get("date_str") or "").strip()
            dt_val = _fin_parse_note_date(d_str, cfg.date_format)
            if dt_val is None:
                continue
            amt_f = float(t.get("amount_rub") or 0.0)
            cur_txt = sal_path.read_text(encoding="utf-8-sig", errors="ignore")
            if _tx_already_in_text(cur_txt, d_str, amt_f):
                continue
            desc_s = _link_fin_fragment(str(t.get("description") or ""), vindex, linker, proper_nouns)
            entry_txt = f"+{_fmt_rub(amt_f)} - {desc_s}"
            if _unified_write_storage(sal_path, dt_val, d_str, entry_txt, preferred_mode="auto", backup_tag="pzgo_salary"):
                salary_added += 1
        if salary_added:
            log.info("[FINANCE] В Зарплата на ПЗГО.md добавлено %d записей дохода (через unified_storage).", salary_added)

    # 2. Существующие отдельные заметки «Движение средств/финансов в ...» / «Расходы в ...» (хронологическая сортировка через unified_storage)
    for _, md in vindex.regular_notes:
        mm = MONTHLY_MOVEMENT_RE.search(md.stem)
        if not mm:
            continue
        m_num = MONTHS_PREP_RU.get(norm_key(mm.group(1)))
        y_num = int(mm.group(2))
        if not m_num:
            continue
        expenses_only = md.stem.lower().startswith("расходы")
        m_txs = [
            t for t in txs
            if int(t["year"]) == y_num and int(t["month"]) == m_num
            and (not expenses_only or t.get("tx_type") == "expense")
        ]
        if not m_txs:
            continue
        added_here = 0
        for t in sorted(m_txs, key=lambda x: x["date_iso"]):
            d_str = str(t.get("date_str") or "").strip()
            dt_val = _fin_parse_note_date(d_str, cfg.date_format)
            if dt_val is None:
                continue
            amt_f = float(t.get("amount_rub") or 0.0)
            cur_m = md.read_text(encoding="utf-8-sig", errors="ignore")
            if _tx_already_in_text(cur_m, d_str, amt_f):
                continue
            fmt_line = _format_movement_line(t, vindex, linker, proper_nouns)
            clean_body = re.sub(r"^\[\[\d{2}\.\d{2}\.\d{4}\]\]\s*[-–]?\s*", "", fmt_line).strip()
            if _unified_write_storage(md, dt_val, d_str, clean_body, preferred_mode="prepend", backup_tag="monthly_fin_sync"):
                added_here += 1
        if added_here:
            monthly_notes_updated += 1
            monthly_rows_added += added_here
            log.info("[FINANCE] Обновлен %s (+%d записей через unified_storage).", md.name, added_here)

    # 3. Также проверяем подразделы-заголовки «Движение средств в ...» внутри Финансовый учет.md
    fin_p = vindex.find_note("Финансовый учет")
    if fin_p and fin_p.exists():
        raw_f = fin_p.read_text(encoding="utf-8-sig", errors="ignore")
        lines_f = raw_f.splitlines()
        changed_f = False
        # Идем снизу вверх, чтобы вставки не сдвигали индексы
        sec_heads = [(i, m) for i, ln in enumerate(lines_f) if (m := MONTHLY_MOVEMENT_RE.search(ln)) and (ln.lstrip().startswith("#") or not ln.strip().startswith("[["))]
        for idx_h, mm in reversed(sec_heads):
            m_num = MONTHS_PREP_RU.get(norm_key(mm.group(1)))
            y_num = int(mm.group(2))
            if not m_num:
                continue
            # Граница подраздела
            scan = idx_h + 1
            while scan < len(lines_f) and not lines_f[scan].lstrip().startswith("#"):
                scan += 1
            sec_body = "\n".join(lines_f[idx_h:scan])
            m_txs = [t for t in txs if int(t["year"]) == y_num and int(t["month"]) == m_num]
            fresh_sub = [
                _format_movement_line(t, vindex, linker, proper_nouns)
                for t in sorted(m_txs, key=lambda x: x["date_iso"], reverse=True)
                if not _tx_already_in_text(sec_body, t["date_str"], float(t["amount_rub"]))
            ]
            if fresh_sub:
                lines_f[idx_h + 1 : idx_h + 1] = fresh_sub
                changed_f = True
                monthly_rows_added += len(fresh_sub)
        if changed_f:
            backup_file(fin_p, tag="fin_subsec_sync")
            atomic_write_text(fin_p, "\n".join(lines_f).rstrip() + "\n")
            monthly_notes_updated += 1

    return {"salary_added": salary_added, "monthly_notes_updated": monthly_notes_updated, "monthly_rows_added": monthly_rows_added}
DASH_START = "<!-- SMART_DASHBOARD_START -->"
DASH_END = "<!-- SMART_DASHBOARD_END -->"

MONTHS_NUM_TO_PREP = {
    1: "январе", 2: "феврале", 3: "марте", 4: "апреле",
    5: "мае", 6: "июне", 7: "июле", 8: "августе",
    9: "сентябре", 10: "октябре", 11: "ноябре", 12: "декабре",
}


def render_smart_dashboard_block(txs: list[dict], analytics: dict, user_reg_block: str, vindex: FullVaultIndex | None = None) -> str:
    cur_y = analytics["year"]
    avg_m = analytics["months_sampled"]
    pct_b, pct_w, pct_s = analytics["pct_base"], analytics["pct_wants"], analytics["pct_save"]

    advice: list[str] = []
    if pct_b > 50.0:
        advice.append(f"базовые нужды ({pct_b}%) выше целевых 50% на {round(pct_b - 50.0, 1)}% - пересмотреть регулярные платежи ЖКХ, транспорта и обязательных покупок")
    else:
        advice.append(f"базовые нужды ({pct_b}%) укладываются в норматив <= 50%")
    if pct_w > 30.0:
        advice.append(f"гибкие траты ({pct_w}%) выше целевых 30% на {round(pct_w - 30.0, 1)}% - главный резерв оптимизации для ускорения подушки")
    if pct_s < 20.0:
        advice.append(f"норма накоплений и инвестиций ({pct_s}%) ниже цели 20% - доработать автоматическое отчисление минимум 20% в день поступления дохода")
    if analytics["liquid_reserve"] <= 0:
        advice.append("в блоке активов ниже не заполнена текущая ликвидная подушка и обязательства - укажите фактические суммы для точного расчёта Net Worth и покрытия подушки")

    lines: list[str] = [
        DASH_START,
        f"## 📊 Дашборд стратегии «Годовой семейный бюджет» (обновлено [[{analytics['ref_date']}]])",
        f"– источник расчёта: {len(txs)} подтверждённых операций из дневников и каталогов движения финансов (база средних: {avg_m} активных мес.)",
        f"– Cash Flow {cur_y}: доходы {_fmt_rub(analytics['year_inc_tot'])} (активный: {_fmt_rub(analytics['year_inc_act'])}, пассивный: {_fmt_rub(analytics['year_inc_pas'])}) | расходы {_fmt_rub(analytics['year_exp_tot'])} | чистые сбережения: {_fmt_rub(analytics['year_net_savings'])}",
        f"– Net Worth (чистые активы): {_fmt_rub(analytics['net_worth'])} (активы: {_fmt_rub(analytics['total_assets'])}, обязательства: {_fmt_rub(analytics['total_debt'])}) | кредитная нагрузка: {analytics['credit_load_pct']}%",
        f"– правило 50/30/20 (факт {cur_y}): базовые нужды {pct_b}% (цель 50%) | гибкие расходы {pct_w}% (цель 30%) | накопления и инвестиции {pct_s}% (цель 20%)",
        "  – обоснование 50/30/20: базовые = Дом и ЖКХ, Повседневные траты, Дети, Транспорт, Страхование, Здоровье, Кредиты/налоги, Питомцы; гибкие = Красота, Развлечения/саморазвитие, Подарки, Путешествия; накопления = Инвестиции + неиспользованный остаток дохода",
        "",
        "### 🛡️ Подушка безопасности и цели SMART (авторасчёт по фактическим категориям)",
        f"– база расчёта: среднемесячные операционные траты {_fmt_rub(analytics['avg_ops_m'])} за последние {avg_m} активных мес. (базовые: {_fmt_rub(analytics['avg_base_m'])}, гибкие: {_fmt_rub(analytics['avg_wants_m'])})",
        f"– форс-мажорный фонд (1 мес. трат): {_fmt_rub(analytics['emergency_1m'])}",
        f"– целевая подушка безопасности (4 мес. трат): {_fmt_rub(analytics['cushion_4m'])} (минимум выживания по базовым нуждам: {_fmt_rub(analytics['base_cushion_4m'])})",
        f"– усиленная подушка (6 мес. трат): {_fmt_rub(analytics['cushion_6m'])} | текущее покрытие резервом: {analytics['cushion_months_covered']} мес. ({_fmt_rub(analytics['liquid_reserve'])})",
        "– актуальные цели SMART:",
    ]
    for sg in analytics["smart_goals"]:
        lines.append(f"  – {sg}")
    if analytics["top_leaks"]:
        lines.append("– «чёрные дыры» (крупнейшие неинвестиционные статьи года):")
        for cat, val in analytics["top_leaks"]:
            lines.append(f"  – {cat}: {_fmt_rub(val)}")
    lines.append("– пояснения и что необходимо дорабатывать (Кайдзен / PDCA):")
    for adv in advice:
        lines.append(f"  – {adv}")
    lines.extend(["", user_reg_block.strip(), DASH_END])

    block = "\n".join(lines)
    return vindex.reconcile_wikilinks(block) if vindex is not None else block


# UNIFIED_FIN_DASHBOARD_SYNC_V13: синхронизация верхних секций (Аналитический дашборд + Подушка SMART + YAML updated) вместе со SMART_DASHBOARD
# TOP_DASH_LINE_SYNC_V14: построчная синхронизация верхних секций Финансовый учет.md (устойчива к CRLF и эмодзи)
def _replace_h2_section_lines(raw_text: str, needle: str, new_section_lines: list[str]) -> str:
    lines = raw_text.splitlines()
    start = None
    low_needle = needle.lower()
    for idx, ln in enumerate(lines):
        st = ln.lstrip()
        if st.startswith("## ") and low_needle in st.lower():
            start = idx
            break
    if start is None:
        return raw_text
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("## "):
            end = j
            break
    replacement = list(new_section_lines) + [""]
    lines[start:end] = replacement
    return "\n".join(lines).rstrip() + "\n"


def _sync_top_finance_sections(raw_text: str, txs: list[dict], analytics: dict) -> str:
    cur_y = analytics['year']
    top_dash = [
        "## 📊 Аналитический дашборд (Сводка)",
        f"– актуальность расчетов: [[{analytics['ref_date']}]] (база средних: {analytics['months_sampled']} активных мес., операций всего: {len(txs)})",
        f"– доходы за {cur_y} год: {_fmt_rub(analytics['year_inc_tot'])} (активный заработок: {_fmt_rub(analytics['year_inc_act'])}, пассивный и прочий: {_fmt_rub(analytics['year_inc_pas'])})",
        f"– расходы за {cur_y} год: {_fmt_rub(analytics['year_exp_tot'])} (базовые нужды: {_fmt_rub(analytics['year_base'])}, гибкие расходы: {_fmt_rub(analytics['year_wants'])}, инвестиции: {_fmt_rub(analytics['year_invest'])})",
        f"– чистые сбережения за {cur_y} год (доходы минус операционные траты): {_fmt_rub(analytics['year_net_savings'])}",
        f"– баланс чистых активов (Net Worth): {_fmt_rub(analytics['net_worth'])} (активы: {_fmt_rub(analytics['total_assets'])}, финансовые обязательства: {_fmt_rub(analytics['total_debt'])})",
        f"– финансовые обязательства (расшифровка): долги физическим лицам по [[долг]] {_fmt_rub(analytics.get('personal_debts_rub', 0.0))} + действующие ИП [[ФССП]] (банки/юрлица) {_fmt_rub(analytics.get('fssp_obligations_rub', 0.0))} ({analytics.get('fssp_source', 'ФССП')})",
        f"– коэффициент кредитной нагрузки: {analytics['credit_load_pct']}% (действующих банковских кредитов нет)",
        f"– правило 50/30/20 (факт года): базовые нужды {analytics['pct_base']}% (цель 50%) / гибкие траты {analytics['pct_wants']}% (цель 30%) / накопления и инвестиции {analytics['pct_save']}% (цель 20%)",
    ]
    cushion_sec = [
        "## 🛡️ Целевой размер подушки безопасности и цели SMART",
        f"– среднемесячные операционные расходы: {_fmt_rub(analytics['avg_ops_m'])} (в том числе базовые нужды: {_fmt_rub(analytics['avg_base_m'])}, гибкие траты: {_fmt_rub(analytics['avg_wants_m'])})",
        f"– форс-мажорный фонд (1 месяц трат): {_fmt_rub(analytics['emergency_1m'])}",
        f"– целевая подушка безопасности (4 месяца трат): {_fmt_rub(analytics['cushion_4m'])} (минимум по базовым нуждам: {_fmt_rub(analytics['base_cushion_4m'])})",
        f"– усиленная подушка безопасности (6 месяцев трат): {_fmt_rub(analytics['cushion_6m'])}",
        f"– текущее покрытие ликвидным резервом: {analytics['cushion_months_covered']} мес. ({_fmt_rub(analytics['liquid_reserve'])})",
        "– цели SMART:",
    ]
    for sg in analytics.get('smart_goals') or []:
        cushion_sec.append(f'  – {sg}')
    if analytics.get('top_leaks'):
        cushion_sec.append("– анализ «черных дыр» (топ-3 статьи расходов года):")
        for cat, val in analytics['top_leaks']:
            cushion_sec.append(f'  – {cat}: {_fmt_rub(val)}')

    out = re.sub(r'(?m)^updated:\s*\d{2}\.\d{2}\.\d{4}\s*$', f"updated: {analytics['ref_date']}", raw_text, count=1)
    out = _replace_h2_section_lines(out, "Аналитический дашборд", top_dash)
    out = _replace_h2_section_lines(out, "Целевой размер подушки безопасности", cushion_sec)
    return out

def upsert_finance_dashboard(
    cfg: Config,
    vindex: FullVaultIndex,
    txs: list[dict],
    analytics: dict,
    user_reg_block: str,
) -> Path | None:
    """Встраивает или обновляет дашборд SMART/50-30-20/подушки в Финансовый учет.md БЕЗ перезаписи исходной статистики."""
    fin_p = vindex.find_note("Финансовый учет")
    if not fin_p or not fin_p.exists():
        log.warning("[FINANCE] Заметка Финансовый учет.md не найдена - создание запрещено правилами Vault.")
        return None

    raw = fin_p.read_text(encoding="utf-8-sig", errors="ignore")
    dash_md = render_smart_dashboard_block(txs, analytics, user_reg_block, vindex=vindex)

    if DASH_START in raw and DASH_END in raw:
        updated = re.sub(
            rf"{re.escape(DASH_START)}[\s\S]*?{re.escape(DASH_END)}",
            lambda _: dash_md,
            raw,
            count=1,
        )
    else:
        # Убираем отдельный старый блок USER_REG, если он уже был вне маркеров дашборда, чтобы не было дубля
        cleaned_raw = re.sub(
            rf"\n*{re.escape(USER_REG_START)}[\s\S]*?{re.escape(USER_REG_END)}\n*",
            "\n\n",
            raw,
        ).rstrip()
        updated = cleaned_raw + "\n\n---\n\n" + dash_md + "\n"

    if updated != raw:
        backup_file(fin_p, tag="fin_dash_upsert")
        atomic_write_text(fin_p, ensure_clickable_dates_in_md(_sync_top_finance_sections(ensure_clickable_dates_in_md(updated), txs, analytics)))
        log.info("[FINANCE] Неразрушающе обновлён дашборд в %s (исходная статистика сохранена).", fin_p.name)
    return fin_p


def _resolve_monthly_finance_dir(cfg: Config, vindex: FullVaultIndex) -> Path:
    for _, md in vindex.regular_notes:
        if MONTHLY_MOVEMENT_RE.search(md.stem) and "движение финансов" in md.stem.lower():
            return md.parent
    ctrl_hub = vindex.find_note("Ежемесячный контроль движения средств")
    if ctrl_hub and ctrl_hub.exists():
        return ctrl_hub.parent
    fin_p = vindex.find_note("Финансовый учет")
    if fin_p and fin_p.exists():
        return fin_p.parent
    return cfg.daily_dir


def _ensure_link_in_monthly_hub(vindex: FullVaultIndex, month_stem: str) -> bool:
    hub = vindex.find_note("Ежемесячный контроль движения средств")
    if not hub or not hub.exists():
        return False
    raw = hub.read_text(encoding="utf-8-sig", errors="ignore")
    if f"[[{month_stem}]]".lower() in raw.lower():
        return False
    backup_file(hub, tag="monthly_hub_link")
    lines = raw.splitlines()
    # Вставляем ссылку в начало списка месяцев (сразу после заголовков/вводных ссылок)
    ins = 0
    while ins < len(lines) and (not lines[ins].strip() or lines[ins].lstrip().startswith("#") or lines[ins].startswith("---")):
        ins += 1
    lines.insert(ins, f"[[{month_stem}]]")
    atomic_write_text(hub, "\n".join(lines).rstrip() + "\n")
    log.info("[FINANCE] Добавлена ссылка [[%s]] в %s", month_stem, hub.name)
    return True


def sync_monthly_catalog_with_autocreate(cfg: Config, vindex: FullVaultIndex, ref_date: date | None = None) -> dict:
    """Создаёт (по разрешению владельца) недостающие месячные каталоги «Движение финансов в <месяце> <год>.md» и наполняет их + Зарплата на ПЗГО.md."""
    today = ref_date if ref_date is not None else date.today()
    txs: list[dict] = []
    if FIN_LEDGER_PATH.exists():
        data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
        txs = list(data.get("transactions") or [])

    base_dir = _resolve_monthly_finance_dir(cfg, vindex)
    created_files: list[str] = []

    # Собираем все месяцы текущего года, по которым есть операции + обязательно текущий месяц (например декабрь 2026)
    target_months: set[tuple[int, int]] = {(today.year, today.month)}
    for t in txs:
        y_v, m_v = int(t["year"]), int(t["month"])
        if y_v == today.year and (y_v, m_v) <= (today.year, today.month):
            target_months.add((y_v, m_v))

    for y_num, m_num in sorted(target_months):
        m_prep = MONTHS_NUM_TO_PREP.get(m_num, "")
        if not m_prep:
            continue
        stem_fin = f"Движение финансов в {m_prep} {y_num}"
        stem_fin_g = f"Движение финансов в {m_prep} {y_num} года"
        stem_sr = f"Движение средств в {m_prep} {y_num}"
        stem_sr_g = f"Движение средств в {m_prep} {y_num} года"
        existing = (
            vindex.find_note(stem_fin_g)
            or vindex.find_note(stem_fin)
            or vindex.find_note(stem_sr_g)
            or vindex.find_note(stem_sr)
        )
        if existing and existing.exists():
            _ensure_link_in_monthly_hub(vindex, existing.stem)
            continue

        new_path = base_dir / f"{stem_fin}.md"
        hub_note = vindex.find_note("Ежемесячный контроль движения средств")
        hub_link = f"[[{hub_note.stem}]]\n\n" if (hub_note and hub_note.exists()) else ""
        atomic_write_text(new_path, hub_link)
        created_files.append(new_path.name)
        log.info("[FINANCE] Создан месячный каталог (разрешённый календарный тип): %s", new_path)
        _ensure_link_in_monthly_hub(vindex, stem_fin)

    # Перестраиваем индекс, чтобы sync_existing_monthly_and_salary_notes увидел созданные файлы и наполнил их
    vindex_fresh = FullVaultIndex.build(cfg)
    sync_res = sync_existing_monthly_and_salary_notes(cfg, vindex_fresh)
    sync_res["created_monthly_files"] = created_files
    return sync_res

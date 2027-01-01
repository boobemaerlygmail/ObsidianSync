from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.active_director_v4 import clean_for_telegram
from bricks.finance_ssot_v3 import (
    MONTH_NAMES_NOM,
    NUM_PAT,
    P,
    RUB_ALT,
    FinancialTx,
    MarkdownFinanceSSOT,
    OperatorFinanceProfile,
    VaultEntityAutoLinker,
    _alt,
    _clean_visible_desc,
    _strip_wikilinks,
    fmt_minor,
    to_minor,
)
from lego_core import Config, FullVaultIndex, atomic_write_text, backup_file, log

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
BACKUP_DIR = BASE_DIR / "backups"
PROFILE_PATH = HANDOFF_DIR / "finance_profile.json"
DEFAULT_PROFILE_PATH = HANDOFF_DIR / "default_finance_profile.json"
LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
AUDIT_REPORT_PATH = HANDOFF_DIR / "finance_audit_report.md"
MIGRATION_FLAG_PATH = HANDOFF_DIR / "finance_ssot_v33_migrated.json"

MONTH_WORD_TO_NOM = {
    "январе": "январь", "январь": "январь", "января": "январь",
    "феврале": "февраль", "февраль": "февраль", "февраля": "февраль",
    "марте": "март", "март": "март", "марта": "март",
    "апреле": "апрель", "апрель": "апрель", "апреля": "апрель",
    "мае": "май", "май": "май", "мая": "май",
    "июне": "июнь", "июнь": "июнь", "июня": "июнь",
    "июле": "июль", "июль": "июль", "июля": "июль",
    "августе": "август", "август": "август", "августа": "август",
    "сентябре": "сентябрь", "сентябрь": "сентябрь", "сентября": "сентябрь",
    "октябре": "октябрь", "октябрь": "октябрь", "октября": "октябрь",
    "ноябре": "ноябрь", "ноябрь": "ноябрь", "ноября": "ноябрь",
    "декабре": "декабрь", "декабрь": "декабрь", "декабря": "декабрь",
}
MONTH_NOM_TO_NUM = {v.lower(): k for k, v in MONTH_NAMES_NOM.items()}

SALARY_MONTH_HDR_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\*\*)?(?:[Вв]о?\s+)?("
    + P.join(sorted(MONTH_WORD_TO_NOM.keys(), key=len, reverse=True))
    + r")\s+(20\d{2})(?:\s*года?)?(.*)$",
    flags=re.IGNORECASE,
)
SALARY_PAYOUT_RE = re.compile(
    r"^([ \t]*)(?:" + _alt([r"\d+[.)]", r"[-*–•]"]) + r"\s+)?(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*[-–:+]?\s*(" + NUM_PAT + r")\b(.*)$",
    flags=re.IGNORECASE,
)
PENSION_LINE_RE = re.compile(
    r"^[ \t]*(?:" + _alt([r"[-*–•]", r"\d+[.)]"]) + r"\s+)?(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*\+?\s*(" + NUM_PAT + r")\s*" + RUB_ALT + r"(.*)$",
    flags=re.IGNORECASE,
)
CONTROL_OR_NOISE_RE = re.compile(
    _alt([
        r"^[ \t]*(?:[-*–•]\s*)?" + _alt(["🟥", "⏸️?", "🟡", "🟢", "🔴", "📋", "✅", "⚠️"]),
        r"^[ \t]*[-*–•]\s*\[[ xX/\-~]\]",
        r"\*\(\s*" + _alt(["ход", "из", "условие", r"не\s+выполнено"]),
        r"\bили\s+возврат\b", r"\bв\s+ожидании\b", r"\bпопытались\b",
        r"\bдолжна\s+поступить\b", r"\bк\s+возврату\b", r"\bутром\s+сходить\b",
        r"\bсходить\s+к\b", r"\bзабрать\s+из\s+холодильника\b",
        r"\bдля\s+проверки\s+работоспособности\b",
        r"автоучет", r"автоучёт", r"получено\s+за\s+период", r"pro-аккаунта\s+google",
    ]),
    flags=re.IGNORECASE,
)
FUTURE_OR_PLAN_RE = re.compile(
    _alt([
        r"не\s+удалось", r"не\s+выдал", r"отложен", r"отказал", r"завтра", r"запланировал",
        r"план\w*", r"нужно\s+", r"надо\s+", r"требуется\s+", r"цель\s+", r"хочу\s+",
        r"прогноз", r"должен\s+", r"если\s+", r"порог\s+", r"лимит\s+", r"выручк",
        r"прибыл", r"бюджет\s+на", r"начисли\w*\s+должн", r"утром\s+сходить", r"забрать\s+у\b",
    ]),
    flags=re.IGNORECASE,
)
ESTIMATE_CUE_RE = re.compile(_alt([r"примерно", r"около\s+\d", r"ориентировоч", r"приблизительн", r"~"]), flags=re.IGNORECASE)
EXPENSE_FACT_RE = re.compile(
    _alt([
        r"потрач\w*", r"потратил\w*", r"купил\w*", r"куплен\w*", r"выкуп\w*", r"закупил\w*",
        r"оплатил\w*", r"оплачен\w*", r"заплатил\w*", r"заправил\w*", r"отдал\w*",
        r"передал\w*", r"внес\w*", r"внёс\w*", r"скинул\w*", r"выдал\w*",
        r"перевел\w*", r"перевёл\w*", r"списал\w*", r"вышл[оа]\s+на", r"обошл\w*", r"чек\s+на",
    ]) + r"\s+[^0-9\r\n;]{0,110}?(" + NUM_PAT + r")\s*" + RUB_ALT,
    flags=re.IGNORECASE,
)
INCOME_FACT_RE = re.compile(
    _alt([
        r"получил\w*", r"поступил\w*", r"зачислил\w*", r"выплатил\w*",
        r"пришл[оаи]\s+[^0-9\r\n;]{0,35}", r"доход\s+", r"вернул\w*", r"возврат\s+",
    ]) + r"\s*[^0-9\r\n;]{0,110}?(" + NUM_PAT + r")\s*" + RUB_ALT,
    flags=re.IGNORECASE,
)
PASSIVE_DIRECT_RE = re.compile(
    _alt([
        r"боев\w*", r"ветеран\w*", r"едв\b", r"вбд\b",
        r"найм\w*\s+жиль\w*", r"наём\s+жиль\w*", r"поднаем\w*", r"поднаём\w*",
        r"компенсац\w*\s+(?:за\s+)?" + _alt(["найм", "жиль", "аренд"]) + r"\w*",
        r"пенси[яиюей]\w*", r"дивиденд\w*", r"купон\w*",
    ]) + r"[^0-9\r\n;]{0,60}?(" + NUM_PAT + r")\s*" + RUB_ALT,
    flags=re.IGNORECASE,
)
SKIP_DIARY_SECTIONS = (
    "приоритетные задачи",
    "задачи и планы",
    "план дня",
    "оптимальный план дня",
    "невыполненные задачи",
    "незавершенные задачи",
    "незавершённые задачи",
    "контроль",
    "отложенные задачи",
    "каскад целей",
    "сквозная проверка",
    "уведомления обработки",
    "журнал результатов дня",
    "сводка изменений за день",
    "вектор к целям",
    "ключевые инсайты",
    "отклонения",
    "подготовка на завтра",
    "план на завтра",
    "задачи дня",
)
EXPENSE_CATEGORIES_LOWER = {
    "машина", "транспорт", "повседневные траты", "продукты", "дом и жкх", "жкх",
    "подарки и благотворительность", "красота и уход", "здоровье",
    "развлечения и саморазвитие", "кредитные обязательства и налоги",
}
EXPENSE_SEMANTIC_VERBS = (
    "выкуплено", "выкупил", "заправил", "заправка", "купил", "покупка",
    "потрачено", "потратил", "оплатил", "оплатить", "передал", "отдал",
    "списано", "йогурт", "бензин", "азс", "соль против наледи", "мобильную связь",
    "подарок", "подарк", "перевел", "перевёл",
    "расход", "асход", "расчет", "асчет", "израсходовано", "на оплату",
    "фигурка", "масла", "услуге", "посидели", "ресторан", "кафе", "поход",
    "азвлечения", "развлечения", "кино", "билет", "подписка", "блокнот",
)
STRONG_INCOME_MARKERS = (
    "зарплата на пзго", "зарплаты на пзго", "вторая половина зарплат", "аванс за ",
    "отпускные с пзго", "недоплаченные отпускные", "военная пенсия", "получена пенсия",
    "выплата за боевые", "компенсация за найм", "дивиденд", "купон",
)


def load_operator_profile() -> OperatorFinanceProfile:
    if PROFILE_PATH.exists():
        return OperatorFinanceProfile.from_json_file(PROFILE_PATH)
    if DEFAULT_PROFILE_PATH.exists():
        return OperatorFinanceProfile.from_json_file(DEFAULT_PROFILE_PATH)
    return OperatorFinanceProfile(operator_id="default")


# VAULT_CANONICAL_LINKER_V53: единый канон кликабельных ссылок всего Obsidian Vault
CANON_LINKS_PATH = HANDOFF_DIR / "vault_link_canon.json"


def get_ssot(cfg: Config, vindex: Optional[FullVaultIndex] = None) -> MarkdownFinanceSSOT:
    from bricks.vault_link_canon import VaultCanonicalLinker, build_vault_link_canon
    vi = vindex if vindex is not None else FullVaultIndex.build(cfg)
    if CANON_LINKS_PATH.exists():
        try:
            canon = json.loads(CANON_LINKS_PATH.read_text(encoding="utf-8-sig"))
        except Exception:
            canon = build_vault_link_canon(cfg.vault_root, vi, save_path=CANON_LINKS_PATH)
    else:
        canon = build_vault_link_canon(cfg.vault_root, vi, save_path=CANON_LINKS_PATH)
    linker = VaultCanonicalLinker(canon)
    return MarkdownFinanceSSOT(cfg.vault_root, cfg.daily_dir, HANDOFF_DIR, load_operator_profile(), entity_linker=linker)


def _parse_ru_date(d_s: str) -> Optional[date]:
    try:
        return datetime.strptime((d_s or "").strip(), "%d.%m.%Y").date()
    except Exception:
        return None


def _verify_true_direction(direction: str, raw_cat: str, desc: str, source_group: str = "") -> str:
    if source_group in ("salary", "pension"):
        return "in"
    cat_l = (raw_cat or "").strip().lower()
    desc_l = _strip_wikilinks(desc or "").strip().lower()
    has_strong_inc = any(k in desc_l for k in STRONG_INCOME_MARKERS) or ("активн" in cat_l or "зарплат" in cat_l or "пенси" in cat_l)
    has_exp = any(k in desc_l for k in EXPENSE_SEMANTIC_VERBS)

    if direction == "in":
        if cat_l in EXPENSE_CATEGORIES_LOWER and not has_strong_inc:
            return "out"
        if has_exp and not has_strong_inc and not any(w in desc_l for w in ("возврат", "вернул")):
            return "out"

    if direction == "out":
        if has_strong_inc and not has_exp and cat_l in ("", "повседневные траты", "прочее", "прочее движение средств"):
            return "in"

    return direction


def _parse_salary_note(vindex: FullVaultIndex, salary_note_name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not salary_note_name:
        return [], []
    sal_p = vindex.find_note(salary_note_name)
    if not sal_p or not sal_p.exists():
        return [], []
    txs: list[dict[str, Any]] = []
    accrual_months: list[dict[str, Any]] = []
    cur_m: Optional[dict[str, Any]] = None

    def _flush_m() -> None:
        nonlocal cur_m
        if cur_m is not None:
            cur_m["total_minor"] = int(cur_m["payout_minor"])
            if cur_m["total_minor"] > 0 or cur_m["accrual_note"]:
                accrual_months.append(cur_m)
        cur_m = None

    for idx, ln in enumerate(sal_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines()):
        st = ln.strip()
        if not st or "получено за период" in st.lower():
            continue
        if re.match(r"^[ \t]*(?:📊\s*)?(?:\*\*)?Итого?\s+за\s+[а-яё]+\s+20\d{2}\s*:", ln, flags=re.IGNORECASE):
            continue
        m_hdr = SALARY_MONTH_HDR_RE.match(st) if (len(ln) - len(ln.lstrip(" \t"))) == 0 else None
        if m_hdr:
            _flush_m()
            m_nom = MONTH_WORD_TO_NOM.get(m_hdr.group(1).lower(), m_hdr.group(1).lower())
            note_s = clean_for_telegram(m_hdr.group(3) or "", max_len=160).strip(" :;-–,")
            note_s = re.sub(r"^насчитано\b", "начислено", note_s, flags=re.IGNORECASE)
            if note_s.endswith(".") and not note_s.lower().endswith("руб."):
                note_s = note_s.rstrip(".")
            cur_m = {
                "year": int(m_hdr.group(2)), "month": MONTH_NOM_TO_NUM.get(m_nom, 0),
                "month_nom": m_nom, "accrual_note": note_s, "payout_minor": 0, "payout_cnt": 0, "total_minor": 0,
            }
            continue
        m_pay = SALARY_PAYOUT_RE.match(ln)
        if m_pay:
            dt_v = _parse_ru_date(m_pay.group(2))
            amt_m = to_minor(m_pay.group(3))
            if not dt_v or amt_m <= 0 or amt_m > 500_000_000:
                continue
            desc = _clean_visible_desc(m_pay.group(4) or salary_note_name)
            acc_ym = dt_v.strftime("%Y-%m")
            if cur_m is not None:
                cur_m["payout_minor"] += amt_m
                cur_m["payout_cnt"] += 1
                acc_ym = f"{cur_m['year']:04d}-{cur_m['month']:02d}"
                if cur_m["month_nom"] not in desc.lower():
                    desc = f"{desc} (за {cur_m['month_nom']} {cur_m['year']})".strip()
            sh = hashlib.sha1(f"sal:{dt_v.isoformat()}:{amt_m}:{acc_ym}:{idx}".encode("utf-8")).hexdigest()[:10]
            txs.append({
                "date": dt_v, "accrual_ym": acc_ym, "direction": "in", "amount_minor": amt_m,
                "flow_type": "income_active", "category": "Зарплата и активный доход",
                "sub_category": "", "expense_tier": "base", "description": desc or salary_note_name,
                "source_id": f"salary:{dt_v.isoformat()}:{amt_m}:{sh}", "evidence_level": "bank_export",
                "status": "confirmed", "priority": 100, "source_group": "salary",
            })
    _flush_m()
    dedup_m: dict[tuple[int, int], dict[str, Any]] = {}
    for r in accrual_months:
        k = (int(r["year"]), int(r["month"]))
        if k not in dedup_m:
            dedup_m[k] = r
        else:
            dedup_m[k]["total_minor"] += r["total_minor"]
            dedup_m[k]["payout_cnt"] += r["payout_cnt"]
            if r["accrual_note"] and not dedup_m[k]["accrual_note"]:
                dedup_m[k]["accrual_note"] = r["accrual_note"]
    return txs, sorted(dedup_m.values(), key=lambda x: (x["year"], x["month"]), reverse=True)


def _parse_pension_note(vindex: FullVaultIndex, pension_note_name: str, profile: OperatorFinanceProfile) -> list[dict[str, Any]]:
    if not pension_note_name:
        return []
    pen_p = vindex.find_note(pension_note_name)
    if not pen_p or not pen_p.exists():
        return []
    out: list[dict[str, Any]] = []
    pen_lbl = profile.passive_sub_labels.get("pension", "Военная пенсия")
    for ln in pen_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        m = PENSION_LINE_RE.match(ln.strip())
        if not m:
            continue
        dt_v, amt_m = _parse_ru_date(m.group(1)), to_minor(m.group(2))
        if not dt_v or amt_m <= 0:
            continue
        out.append({
            "date": dt_v, "accrual_ym": dt_v.strftime("%Y-%m"), "direction": "in", "amount_minor": amt_m,
            "flow_type": "income_passive", "category": pen_lbl, "sub_category": "pension", "expense_tier": "base",
            "description": _clean_visible_desc(m.group(3) or "") or f"[[{pen_p.stem}{P}Военная пенсия]]",
            "source_id": f"pension:{dt_v.isoformat()}:{amt_m}", "evidence_level": "bank_export",
            "status": "confirmed", "priority": 100, "source_group": "pension",
        })
    return out


_ATM_OR_SELF_TRANSFER_RE_V35 = re.compile(
    _alt([
        r"банкомат\w*",
        r"на\s+сч[её]т\s+карт\w*",
        r"сняти[ея]\s+наличн\w*",
        r"пополнени[ея]\s+карт\w*",
        r"перевод\s+между\s+своими",
    ]),
    flags=re.IGNORECASE,
)

_LEGAL_OR_GOAL_NON_CASH_RE_V35 = re.compile(
    _alt([
        r"постановлени\w*\s+(?:судебного\s+)?пристав",
        r"обращени\w*\s+взыскан",
        r"отменено\s+обращение\s+взыскания",
        r"сводному\s+ип\b",
        r"на\s+сайте\s+госуслуг",
        r"начислен\w*\s+на\s+общую\s+сумму",
        r"осталось\s+(?:только\s+)?\d+\s+начислен",
        r"финансовая\s+цель",
        r"прожить\s+месяц\s+на",
        r"возможная\s+недоплата",
        r"уведомление\s+от\s+оператора\s+связи",
        r"необходимости\s+внести",
        r"заказ\s+оформлялся",
        r"стоимость\s+составляет",
        r"должны\s+быть\s+переведены",
        r"поставлен\w*\s+на\s+контроль",
        r"уточнить\s+по\s+чеку",
        r"проверил\s+вариант\s+с\s+ресторан",
        r"проверен\s+вариант\s+с\s+ресторан",
        r"mit-\d+", r"y\d{2}-\d{2}", r"защищенн\w*\s+wig", r"wig-слот",
        r"утвердить\s+ежемесячную\s+норму", r"норму\s+пополнения\s+резерва",
        r"из\s+неприкосновенной\s+военной\s+пенсии",
    ]),
    flags=re.IGNORECASE,
)

_FUTURE_OR_PLAN_V35 = re.compile(
    _alt([
        r"не\s+удалось", r"не\s+выдал", r"отложен", r"отказал", r"\bзавтра\b",
        r"запланировал", r"\bплан\w*", r"\bнужно\s+", r"\bнадо\s+", r"\bтребуется\s+",
        r"\bцель\s+", r"\bхочу\s+", r"прогноз", r"\bдолжен\s+", r"\bесли\s+",
        r"порог\s+", r"лимит\s+", r"выручк", r"прибыл", r"бюджет\s+на",
        r"начисли\w*\s+должн", r"утром\s+сходить", r"забрать\s+у\b",
        r"необходимо\s+внести", r"предстоит\s+",
    ]),
    flags=re.IGNORECASE,
)

_PAST_EXPENSE_VERB_V35 = re.compile(
    r"\b" + _alt([
        r"потрач\w*", r"потратил\w*", r"трат[аыу]\b",
        r"купил\w*", r"куплен\w*", r"покупк[аиуе]\b",
        r"выкупил\w*", r"выкуплен\w*", r"закупил\w*", r"закуплен\w*",
        r"оплатил\w*", r"оплачен\w*", r"(?<!для\s)оплат[аыу]\b", r"заплатил\w*",
        r"заправил\w*", r"заправк[аиуе]\b", r"залит[оаы]?\b",
        r"отдал\w*", r"передал\w*", "внес" + _alt([r"\b", r"л[аои]", r"ен[аоы]?"]), r"внёс\w*",
        r"скинул\w*", r"выдал\w*", r"перевел\w*", r"перевёл\w*",
        r"списал\w*", r"списан\w*", r"вышл[оа]\s+на", r"обошл\w*", r"чек\s+на",
        r"произвел\w*\s+оплат", r"произвёл\w*\s+оплат",
    ]),
    flags=re.IGNORECASE,
)

_INFINITIVE_TASK_ONLY_V35 = re.compile(
    r"\b" + _alt([
        r"внести", r"оплатить", r"выкупить", r"купить", r"перевести",
        r"передать", r"заправить", r"заплатить", r"отдать", r"заказать",
    ]) + r"\b",
    flags=re.IGNORECASE,
)

_PAST_INCOME_VERB_V35 = re.compile(
    r"\b" + _alt([
        r"получил\w*", r"получен\w*", r"поступил\w*", r"зачислил\w*", r"зачислен\w*",
        r"зачислени[еяю]\b", r"выплатил\w*", r"выплачен\w*", r"пришл[оаи]\b",
        r"вернул\w*", r"возврат\w*",
    ]),
    flags=re.IGNORECASE,
)

_TOTAL_SUM_V35 = re.compile(
    _alt([r"на\s+общую\s+сумму", r"общая\s+сумма", r"итого\s+затрат[^:]*:", r"итого\s*:?", r"всего\s+на\b", r"на\s+сумму\b"])
    + r"\s*(" + NUM_PAT + r")\s*" + RUB_ALT,
    flags=re.IGNORECASE,
)
_ALL_RUB_V35 = re.compile(r"(" + NUM_PAT + r")\s*" + RUB_ALT, flags=re.IGNORECASE)
_UNIT_OR_REF_BEFORE_V35 = re.compile(r"\b" + _alt(["по", r"в\s+пределах", "около", "вместо", "из"]) + r"\s*$", flags=re.IGNORECASE)
_UNIT_AFTER_V35 = re.compile(r"^\s*" + _alt([r"/\s*" + _alt(["л", "кг", "шт", "мес"]), r"за\s+" + _alt(["литр", r"л\b", "шт", "кг", "пачк", "упак"])]), flags=re.IGNORECASE)
_EVENT_DATE_V35 = re.compile(r"(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?")
_LEADING_DATE_V35 = re.compile(r"^(?:[-*•–]\s*)?(?:[^0-9\r\n]{0,44}?)(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?", flags=re.IGNORECASE)
_FUTURE_DATE_PREP_V35 = re.compile(
    r"\b" + _alt(["до", "на", "к", "после", r"выезд\w*", r"перенесен\w*\s+на", r"запланирован\w*\s+на"]) + r"$",
    flags=re.IGNORECASE,
)
_POLLUTED_DESC_V35 = re.compile(_alt(["самочувствие", "остаточные симптомы", "день чекиста", "днем чекиста", "поздравить льва"]), flags=re.IGNORECASE)
_FOOD_NOT_JKH_V35 = re.compile(_alt(["продукт", "йогурт", "творог", "мандарин", "обед", "клубник", "джем", "сметан", "банан", "торт", "капуст", "мяс", "сало", "купат"]), flags=re.IGNORECASE)
_TRUE_JKH_V35 = re.compile(_alt(["жкх", "нриц", r"рир\b", "квитанц", "коммунальн", "электр", "газ", "интернет", "связ", "сруб", "веранд", "отопител", "тарасков", "подвал", "савчук"]), flags=re.IGNORECASE)
_CONJ_FIN_SPLIT_V35 = re.compile(
    r"\s+и\s+(?=" + _alt([
        r"оплат[аыу]\b", r"оплатил\w*", r"заплатил\w*",
        r"покупк[аиу]\b", r"трат[аыу]\b",
        r"купил\w*", r"выкупил\w*", r"закупил\w*", r"заправил\w*", r"потратил\w*",
        r"отдал\w*", r"передал\w*", r"перевел\w*", r"перевёл\w*",
        r"внес\w*", r"внёс\w*", r"скинул\w*", r"выдал\w*", r"списал\w*",
        r"получил\w*", r"поступил\w*", r"зачислен\w*", r"вернул\w*",
    ]) + ")",
    flags=re.IGNORECASE,
)


def _normalize_expense_category_guard_v35(direction: str, cat: str, desc: str) -> str:
    if direction != "out":
        return cat
    low = _strip_wikilinks(desc or "").lower()
    if (cat or "").strip().lower() in ("дом и жкх", "жкх"):
        if _FOOD_NOT_JKH_V35.search(low) and not _TRUE_JKH_V35.search(low):
            return "Повседневные траты"
        if "соль" in low and "налед" in low and not _TRUE_JKH_V35.search(low):
            return "Повседневные траты"
    return cat


def _is_future_prep_before_date_v35(prefix_text: str) -> bool:
    cleaned = (prefix_text or "").rstrip(" \t[(\"'«")
    return bool(cleaned and _FUTURE_DATE_PREP_V35.search(cleaned))


def _extract_clause_event_date_v35(clause: str, diary_dt: date) -> Optional[date]:
    for m in _EVENT_DATE_V35.finditer(clause or ""):
        before = clause[max(0, m.start() - 32) : m.start()]
        if _is_future_prep_before_date_v35(before):
            continue
        dv = _parse_ru_date(m.group(1))
        if dv is None:
            continue
        if (diary_dt - timedelta(days=30)) <= dv < diary_dt:
            return dv
    return None


def _split_sentence_conj_iter_v35(sentence: str) -> list[str]:
    rub_rx = re.compile(r"\d\s*" + RUB_ALT, flags=re.IGNORECASE)
    parts = [sentence]
    for _ in range(5):
        changed = False
        next_parts: list[str] = []
        for seg in parts:
            split_done = False
            for m in _CONJ_FIN_SPLIT_V35.finditer(seg):
                left_s = seg[: m.start()].strip(" ;,.")
                right_s = seg[m.end() :].strip(" ;,.")
                if left_s and right_s and rub_rx.search(left_s) and rub_rx.search(right_s):
                    next_parts.append(left_s)
                    next_parts.append(right_s)
                    split_done = True
                    changed = True
                    break
            if not split_done:
                next_parts.append(seg)
        parts = next_parts
        if not changed:
            break
    return parts


def _split_finance_clauses_with_dates_v35(line: str, diary_dt: date) -> list[tuple[str, date]]:
    prot = re.sub(r"\b(руб|тыс|коп|ул|д|кв|г|р|л)\.", r"\1<DOT>", line or "", flags=re.IGNORECASE)
    prot = re.sub(r"\b([А-ЯЁ])\.", r"\1<DOT>", prot)
    major_sep = re.compile(_alt([r";", r"\.\s+(?=[А-ЯЁA-Z0-9\[])"]))
    also_sep = re.compile(r",\s*(?:а\s+)?также\s+", flags=re.IGNORECASE)

    out: list[tuple[str, date]] = []
    for raw_sent in major_sep.split(prot):
        sent = raw_sent.replace("<DOT>", ".").strip(" ;,.")
        if not sent:
            continue
        m_lead = _LEADING_DATE_V35.match(sent)
        sent_lead_dt: Optional[date] = None
        if m_lead:
            lead_before = sent[: m_lead.start(1)]
            if not _is_future_prep_before_date_v35(lead_before):
                dv = _parse_ru_date(m_lead.group(1))
                if dv is not None and (diary_dt - timedelta(days=30)) <= dv <= diary_dt:
                    sent_lead_dt = dv

        for also_idx, also_seg in enumerate(also_sep.split(sent)):
            seg_clean = also_seg.strip(" ;,.")
            if not seg_clean:
                continue
            seg_inherited_dt = sent_lead_dt if also_idx == 0 else None
            for sc in _split_sentence_conj_iter_v35(seg_clean):
                own_dt = _extract_clause_event_date_v35(sc, diary_dt)
                eff_dt = own_dt or seg_inherited_dt or diary_dt
                out.append((sc, eff_dt))
    return out


def _is_composite_unsplit_desc_v35(desc: str, ref_dt: date) -> bool:
    rub_rx = re.compile(r"\d\s*" + RUB_ALT, flags=re.IGNORECASE)
    clauses = _split_finance_clauses_with_dates_v35(desc or "", ref_dt)
    money_clauses = [c for c, _ in clauses if rub_rx.search(c) and _extract_clause_amount_minor_v35(c) >= 1000]
    return len(money_clauses) >= 2


def _extract_clause_amount_minor_v35(clause: str) -> int:
    m_tot = _TOTAL_SUM_V35.search(clause)
    if m_tot:
        return to_minor(m_tot.group(1))

    found: list[int] = []
    for m in _ALL_RUB_V35.finditer(clause):
        before = clause[max(0, m.start() - 18) : m.start()]
        after = clause[m.end() : m.end() + 20]
        if _UNIT_OR_REF_BEFORE_V35.search(before) or _UNIT_AFTER_V35.search(after):
            continue
        val_m = to_minor(m.group(1))
        if val_m > 0:
            found.append(val_m)

    if not found:
        return 0
    if len(found) == 1:
        return found[0]
    if abs(found[0] - sum(found[1:])) <= 200:
        return found[0]
    return found[0]


def _extract_people_safe_v35(text: str) -> set[str]:
    try:
        from bricks.dedup_core import extract_people_stems
        return extract_people_stems(text)
    except Exception:
        return set()


def _is_same_fin_tx_v35(ex: dict[str, Any], cand: dict[str, Any]) -> tuple[bool, bool]:
    """Единый детерминированный сопоставитель транзакций по всему SSOT."""
    from bricks.dedup_core import is_fin_mirror_duplicate

    if ex.get("source_id") and cand.get("source_id") and ex["source_id"] == cand["source_id"]:
        return True, False

    day_diff = abs((ex["date"] - cand["date"]).days)
    amt_diff = abs(int(ex["amount_minor"]) - int(cand["amount_minor"]))
    if amt_diff > 200:
        return False, False

    ex_grp = str(ex.get("source_group") or "")
    c_grp = str(cand.get("source_group") or "")
    both_diary = ex_grp.startswith("diary_") and c_grp.startswith("diary_")
    ex_auth = ex_grp in ("salary", "pension")
    c_auth = c_grp in ("salary", "pension")

    if ex["direction"] != cand["direction"]:
        if day_diff == 0 and is_fin_mirror_duplicate(
            ex["direction"],
            int(ex["amount_minor"]),
            f"{ex.get('category', '')}: {ex.get('description', '')}",
            cand["direction"],
            int(cand["amount_minor"]),
            f"{cand.get('category', '')}: {cand.get('description', '')}",
        ):
            return True, True
        return False, False

    p_ex = _extract_people_safe_v35(ex.get("description", ""))
    p_c = _extract_people_safe_v35(cand.get("description", ""))
    if p_ex and p_c and not p_ex.intersection(p_c):
        return False, False

    tok_ex = _semantic_tokens(f"{ex.get('description', '')} {ex.get('category', '')}")
    tok_c = _semantic_tokens(f"{cand.get('description', '')} {cand.get('category', '')}")
    shared_tok = bool(tok_ex.intersection(tok_c))
    same_cat = (str(ex.get("category") or "").strip().lower() == str(cand.get("category") or "").strip().lower())
    same_desc = (_strip_wikilinks(ex.get("description", "")).lower() == _strip_wikilinks(cand.get("description", "")).lower())

    if day_diff == 0:
        if same_desc or shared_tok:
            return True, False
        if (ex_auth or c_auth) and ex.get("flow_type") == cand.get("flow_type"):
            return True, False
        if not both_diary and ex_grp != c_grp and same_cat:
            return True, False
        return False, False

    if 1 <= day_diff <= 2 and not both_diary and ex_grp != c_grp and (ex_auth or c_auth):
        if ex.get("flow_type") == cand.get("flow_type"):
            return True, False

    return False, False


def _extract_diary_events(dt_v: date, raw_text: str) -> list[dict[str, Any]]:
    from lego_core import split_frontmatter

    _, body = split_frontmatter(raw_text or "")
    out: list[dict[str, Any]] = []
    skip_block = False
    in_code = False
    in_auto = False

    for line_idx, ln in enumerate(body.splitlines()):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not st:
            continue
        if "<!-- OPERATOR_COACH_START -->" in st or "<!-- GOAL_CASCADE_START -->" in st:
            in_auto = True
            continue
        if "<!-- OPERATOR_COACH_END -->" in st or "<!-- GOAL_CASCADE_END -->" in st:
            in_auto = False
            continue
        if in_auto:
            continue
        if st.startswith("#"):
            hdr_low = st.lstrip("#").strip().lower()
            skip_block = any(k in hdr_low for k in SKIP_DIARY_SECTIONS)
            continue
        if skip_block or CONTROL_OR_NOISE_RE.search(st) or not re.search(r"\d\s*" + RUB_ALT, st, flags=re.IGNORECASE):
            continue

        for cl_idx, (clause, eff_dt) in enumerate(_split_finance_clauses_with_dates_v35(st, dt_v)):
            if not re.search(r"\d\s*" + RUB_ALT, clause, flags=re.IGNORECASE):
                continue
            if (
                CONTROL_OR_NOISE_RE.search(clause)
                or _ATM_OR_SELF_TRANSFER_RE_V35.search(clause)
                or _LEGAL_OR_GOAL_NON_CASH_RE_V35.search(clause)
                or _FUTURE_OR_PLAN_V35.search(clause)
            ):
                continue

            has_past_exp = bool(_PAST_EXPENSE_VERB_V35.search(clause))
            has_past_inc = bool(_PAST_INCOME_VERB_V35.search(clause))
            has_pas_dir = bool(PASSIVE_DIRECT_RE.search(clause))

            if _INFINITIVE_TASK_ONLY_V35.search(clause) and not (has_past_exp or has_past_inc):
                continue

            direction = ""
            if has_past_exp and not has_past_inc:
                direction = "out"
            elif has_past_inc and not has_past_exp:
                direction = "in"
            elif has_past_exp and has_past_inc:
                m_e = _PAST_EXPENSE_VERB_V35.search(clause)
                m_i = _PAST_INCOME_VERB_V35.search(clause)
                direction = "out" if (m_e and m_i and m_e.start() <= m_i.start()) else "in"
            elif has_pas_dir:
                direction = "in"
            else:
                continue

            amt_m = _extract_clause_amount_minor_v35(clause)
            if amt_m < 1000 or amt_m > 500_000_000:
                continue

            is_est = bool(ESTIMATE_CUE_RE.search(clause))
            dh = hashlib.sha1(f"diary:{eff_dt.isoformat()}:{direction}:{amt_m}:{line_idx}:{cl_idx}".encode("utf-8")).hexdigest()[:10]
            out.append({
                "date": eff_dt,
                "accrual_ym": eff_dt.strftime("%Y-%m"),
                "direction": direction,
                "amount_minor": amt_m,
                "description": _clean_visible_desc(clause),
                "source_id": f"diary:{eff_dt.isoformat()}:{dh}",
                "evidence_level": "estimate_voice" if is_est else "diary_text",
                "status": "estimated" if is_est else "confirmed",
                "priority": 45 if is_est else 72,
                "source_group": f"diary_{eff_dt.isoformat()}",
            })
    return out


def _expand_composite_md_tx_noloss_v35(
    ssot: MarkdownFinanceSSOT,
    t: FinancialTx,
    dt_v: date,
    year: int,
    month: int,
) -> list[dict[str, Any]]:
    """No-Loss переразбивка композитной md-записи: оставляет только подклаузу,
    соответствующую t.amount_minor, не теряя запись и не плодя дубли на чужие даты."""
    expanded = _extract_diary_events(dt_v, t.description or "")
    matched = [ev for ev in expanded if abs(int(ev["amount_minor"]) - int(t.amount_minor)) <= 200]
    out: list[dict[str, Any]] = []
    for ev in matched:
        if ev["date"].year != year or ev["date"].month != month:
            continue
        fl_e, cat_e, sub_e, tier_e = ssot.classify(ev["direction"], ev["amount_minor"], ev["description"])
        cat_e = _normalize_expense_category_guard_v35(ev["direction"], cat_e, ev["description"])
        ev.update({
            "flow_type": fl_e,
            "category": cat_e,
            "sub_category": sub_e,
            "expense_tier": tier_e,
            "priority": 35,
            "source_group": f"md_split_{year}_{month}",
        })
        out.append(ev)
    return out


def reconcile_month_ssot(
    cfg: Config,
    vindex: FullVaultIndex,
    year: int,
    month: int,
    ref_today: Optional[date] = None,
    sync_downstream: bool = True,
    dry_run: bool = False,
    stop_loss_min_txs: int = 5,
) -> dict[str, Any]:
    """Детерминированная идемпотентная No-Loss сверка месяца (SSOT v3.5 + Write-Audit-Publish + Stop-Loss)."""
    today = ref_today or date.today()
    ssot = get_ssot(cfg, vindex)
    prof = ssot.profile

    sal_items, _ = _parse_salary_note(vindex, prof.salary_note_name)
    pen_items = _parse_pension_note(vindex, prof.pension_note_name, prof)

    candidates: list[dict[str, Any]] = [it for it in sal_items if it["date"].year == year and it["date"].month == month]
    candidates.extend(it for it in pen_items if it["date"].year == year and it["date"].month == month)

    md_input_count = 0
    dropped_noise = 0
    reexpanded_composite = 0
    shifted_dates = 0

    p_m = ssot.month_note_path(year, month)
    if p_m.exists():
        m_txs, _ = ssot.parse_month_markdown(year, month)
        for t in m_txs:
            if t.status in ("superseded", "void"):
                continue
            md_input_count += 1
            desc_s = t.description or ""
            dt_v = date.fromisoformat(t.cash_date)
            if (
                CONTROL_OR_NOISE_RE.search(desc_s)
                or CONTROL_OR_NOISE_RE.search(t.category)
                or _ATM_OR_SELF_TRANSFER_RE_V35.search(desc_s)
                or _LEGAL_OR_GOAL_NON_CASH_RE_V35.search(desc_s)
                or (_INFINITIVE_TASK_ONLY_V35.search(desc_s) and not _PAST_EXPENSE_VERB_V35.search(desc_s) and not _PAST_INCOME_VERB_V35.search(desc_s))
            ):
                dropped_noise += 1
                continue
            if _is_composite_unsplit_desc_v35(desc_s, dt_v):
                sub_cands = _expand_composite_md_tx_noloss_v35(ssot, t, dt_v, year, month)
                if sub_cands:
                    reexpanded_composite += 1
                    candidates.extend(sub_cands)
                    continue
            own_dt = _extract_clause_event_date_v35(desc_s, dt_v)
            eff_dt = own_dt or dt_v
            if eff_dt != dt_v:
                shifted_dates += 1
            if eff_dt.year != year or eff_dt.month != month:
                continue
            true_dir = _verify_true_direction(t.direction, t.category, desc_s, "md")
            fl, cat, sub, tier = ssot.classify(true_dir, t.amount_minor, desc_s, raw_cat=t.category)
            cat = _normalize_expense_category_guard_v35(true_dir, cat, desc_s)
            is_polluted = bool(_POLLUTED_DESC_V35.search(desc_s))
            candidates.append({
                "date": eff_dt, "accrual_ym": t.accrual_ym, "direction": true_dir, "amount_minor": t.amount_minor,
                "flow_type": fl, "category": cat, "sub_category": sub, "expense_tier": tier,
                "description": desc_s, "source_id": t.source_id or f"md_v35:{t.tx_id}",
                "evidence_level": t.evidence_level, "status": t.status,
                "priority": 15 if (true_dir != t.direction) else (20 if is_polluted else (85 if "[[" in desc_s else 78)),
                "source_group": f"md_{year}_{month}",
            })

    m_start = date(year, month, 1)
    m_next = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    for dt_v, dp in sorted(getattr(vindex, "dated_notes", {}).items()):
        if dt_v < m_start or dt_v > min(today, m_next + timedelta(days=2)) or not dp.exists():
            continue
        for ev in _extract_diary_events(dt_v, dp.read_text(encoding="utf-8-sig", errors="ignore")):
            if ev["date"].year != year or ev["date"].month != month:
                continue
            fl, cat, sub, tier = ssot.classify(ev["direction"], ev["amount_minor"], ev["description"])
            cat = _normalize_expense_category_guard_v35(ev["direction"], cat, ev["description"])
            ev.update({"flow_type": fl, "category": cat, "sub_category": sub, "expense_tier": tier})
            candidates.append(ev)

    candidates.sort(
        key=lambda c: (
            int(c.get("priority", 50)),
            1 if (c["amount_minor"] % 100 != 0) else 0,
            1 if "[[" in c.get("description", "") else 0,
            -len(c.get("description", "")) if c.get("priority", 50) <= 25 else len(c.get("description", "")),
        ),
        reverse=True,
    )

    kept: list[dict[str, Any]] = []
    dups_removed = 0
    mirrors_removed = 0
    for c in candidates:
        matched_dup = False
        matched_mirror = False
        for ex in kept:
            is_d, is_m = _is_same_fin_tx_v35(ex, c)
            if is_d:
                matched_dup = True
                matched_mirror = is_m
                break
        if matched_dup:
            if matched_mirror:
                mirrors_removed += 1
            else:
                dups_removed += 1
        else:
            kept.append(c)

    tx_objs: list[FinancialTx] = []
    for c in kept:
        tx_h = hashlib.sha1(f"{c['date'].isoformat()};{c['direction']};{c['amount_minor']};{c['source_id']}".encode("utf-8")).hexdigest()[:12]
        tx_objs.append(FinancialTx(
            tx_id=f"tx_{tx_h}", cash_date=c["date"].isoformat(),
            accrual_ym=c.get("accrual_ym") or c["date"].strftime("%Y-%m"),
            direction=c["direction"], flow_type=c["flow_type"], category=c["category"],
            sub_category=c.get("sub_category", ""), expense_tier=c.get("expense_tier", "base"),
            amount_minor=int(c["amount_minor"]), orig_amount_minor=int(c["amount_minor"]),
            orig_currency=prof.base_currency, status=c.get("status", "confirmed"),
            evidence_level=c.get("evidence_level", "manual_entry"),
            source_id=c["source_id"], description=c["description"] or c["category"],
        ))

    # WAP Historical Stop-Loss: не позволяем обнулить закрытый исторический месяц с >= stop_loss_min_txs записями
    closed_cutoff = date(today.year, today.month, 1) - timedelta(days=35)
    stop_loss_triggered = bool(m_start < closed_cutoff and md_input_count >= stop_loss_min_txs and len(tx_objs) == 0)

    changed_md = False
    if (not dry_run) and (not stop_loss_triggered) and (tx_objs or p_m.exists()):
        with ssot.lock():
            _, changed_md = ssot.write_month_markdown(year, month, tx_objs, ref_today=today)

    if (not dry_run) and sync_downstream:
        years = _discover_all_movement_years(ssot, vindex, today.year)
        _export_downstream_ledger_cache(ssot, years)
        _sync_linked_analytics_notes(cfg, today.year, today, ssot)
        _write_audit_report(ssot, today.year, today)

    return {
        "ym": f"{year:04d}-{month:02d}",
        "md_input": md_input_count,
        "kept_txs": len(tx_objs),
        "dropped_noise": dropped_noise,
        "reexpanded_composite": reexpanded_composite,
        "dups_removed": dups_removed,
        "mirrors_removed": mirrors_removed,
        "shifted_dates": shifted_dates,
        "stop_loss_triggered": stop_loss_triggered,
        "month_md_changed": changed_md,
        "dry_run": dry_run,
    }


def _discover_all_movement_years(ssot: MarkdownFinanceSSOT, vindex: FullVaultIndex, current_year: int) -> list[int]:
    years: set[int] = {current_year}
    paths = [p for _, p in getattr(vindex, "regular_notes", [])]
    if ssot.daily_dir.exists():
        paths.extend(ssot.daily_dir.glob("*.md"))
    for p in paths:
        low = p.stem.lower()
        if "движение финансов" in low or low.startswith("расходы в "):
            m_y = re.search(r"(20\d{2})", low)
            if m_y:
                years.add(int(m_y.group(1)))
    return sorted(years, reverse=True)


def _find_pre_v32_backup_files(stem: str) -> list[Path]:
    if not BACKUP_DIR.exists():
        return []
    out: list[Path] = []
    for p in BACKUP_DIR.rglob("*.md"):
        if stem.lower() in p.name.lower() and any(tag in p.name.lower() for tag in ("ssot_v32_month", "ssot_v3_month", "ssot_fin_audit", "periodic_fin_reports")):
            out.append(p)
    out.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return out[:2]


def _semantic_tokens(s: str) -> set[str]:
    stop = {"руб", "наличные", "наличными", "карта", "карту", "перевод", "покупка", "оплата", "расход", "доход", "прочее", "движение", "средств", "повседневные", "траты"}
    words = [w for w in re.findall(r"[а-яёa-z]{4,}", _strip_wikilinks(s or "").lower().replace("ё", "е")) if w not in stop]
    try:
        from bricks.dedup_core import simple_ru_stem
        return {simple_ru_stem(w) for w in words}
    except Exception:
        return {w[:6] for w in words}


def _export_downstream_ledger_cache(ssot: MarkdownFinanceSSOT, years: list[int]) -> tuple[list[FinancialTx], bool]:
    min_y, max_y = (min(years), max(years)) if years else (date.today().year, date.today().year)
    all_active = ssot.load_verified_range(date(min_y, 1, 1), date(max_y, 12, 31), persist_human_edits=True)
    serial = [t.to_legacy_ledger_dict() for t in all_active]
    prev_txs, prev_ver = None, ""
    if LEDGER_PATH.exists():
        try:
            old_d = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(old_d, dict):
                prev_txs, prev_ver = old_d.get("transactions"), str(old_d.get("ssot_version") or "")
        except Exception:
            pass
    if prev_ver != "v3.3" or prev_txs != serial:
        if LEDGER_PATH.exists():
            backup_file(LEDGER_PATH, tag="ssot_v33_cache")
        payload = {
            "updated": datetime.now().strftime("%d.%m.%Y %H:%M"), "ssot_version": "v3.3",
            "primary_source": "Ежемесячный контроль -> Движение финансов (чистый Markdown + вики-ссылки + Sidecar)",
            "transactions": serial,
        }
        atomic_write_text(LEDGER_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return all_active, True
    return all_active, False


def migrate_all_periods_to_ssot_v33(
    cfg: Config,
    vindex: FullVaultIndex,
    recover_from_backups: bool = True,
    ref_today: Optional[date] = None,
) -> dict[str, Any]:
    today = ref_today or date.today()
    ssot = get_ssot(cfg, vindex)
    prof = ssot.profile
    years = _discover_all_movement_years(ssot, vindex, today.year)
    sal_items, _ = _parse_salary_note(vindex, prof.salary_note_name)
    pen_items = _parse_pension_note(vindex, prof.pension_note_name, prof)

    total_files = total_canon = total_mirrors = total_dups = total_signs = total_noise = total_recovered_bkp = 0

    for yr in years:
        candidates: list[dict[str, Any]] = [it for it in sal_items if it["date"].year == yr]
        candidates.extend(it for it in pen_items if it["date"].year == yr)

        for m_num in range(1, 13):
            p_m = ssot.month_note_path(yr, m_num)
            if p_m.exists():
                m_txs, _ = ssot.parse_month_markdown(yr, m_num)
                for t in m_txs:
                    if t.status in ("superseded", "void"):
                        continue
                    if CONTROL_OR_NOISE_RE.search(t.description) or CONTROL_OR_NOISE_RE.search(t.category):
                        total_noise += 1
                        continue
                    dt_v = date.fromisoformat(t.cash_date)
                    if dt_v.year != yr:
                        continue
                    true_dir = _verify_true_direction(t.direction, t.category, t.description, "md")
                    if true_dir != t.direction:
                        total_signs += 1
                    fl, cat, sub, tier = ssot.classify(true_dir, t.amount_minor, t.description, raw_cat=t.category)
                    candidates.append({
                        "date": dt_v, "accrual_ym": t.accrual_ym, "direction": true_dir, "amount_minor": t.amount_minor,
                        "flow_type": fl, "category": cat, "sub_category": sub, "expense_tier": tier,
                        "description": t.description, "source_id": t.source_id or f"md_v33:{t.tx_id}",
                        "evidence_level": t.evidence_level, "status": t.status,
                        "priority": 90 if "[[" in t.description else 82,
                        "source_group": f"md_{yr}_{m_num}", "sign_was_flipped": (true_dir != t.direction),
                    })

            if recover_from_backups and yr == today.year:
                for bkp_p in _find_pre_v32_backup_files(p_m.stem):
                    try:
                        b_txs, _ = ssot.parse_markdown_text(bkp_p.read_text(encoding="utf-8-sig", errors="ignore"), yr, m_num, bkp_p.stem)
                    except Exception:
                        continue
                    for t in b_txs:
                        if t.status in ("superseded", "void"):
                            continue
                        if CONTROL_OR_NOISE_RE.search(t.description) or CONTROL_OR_NOISE_RE.search(t.category):
                            continue
                        dt_v = date.fromisoformat(t.cash_date)
                        if dt_v.year != yr:
                            continue
                        true_dir = _verify_true_direction(t.direction, t.category, t.description, "bkp")
                        fl, cat, sub, tier = ssot.classify(true_dir, t.amount_minor, t.description, raw_cat=t.category)
                        candidates.append({
                            "date": dt_v, "accrual_ym": t.accrual_ym, "direction": true_dir, "amount_minor": t.amount_minor,
                            "flow_type": fl, "category": cat, "sub_category": sub, "expense_tier": tier,
                            "description": t.description, "source_id": t.source_id or f"bkp:{t.tx_id}",
                            "evidence_level": t.evidence_level, "status": t.status,
                            "priority": 75,
                            "source_group": f"bkp_{yr}_{m_num}", "sign_was_flipped": (true_dir != t.direction),
                            "from_backup": True,
                        })

        for dt_v, dp in sorted(getattr(vindex, "dated_notes", {}).items()):
            if dt_v.year != yr or not dp.exists():
                continue
            for ev in _extract_diary_events(dt_v, dp.read_text(encoding="utf-8-sig", errors="ignore")):
                fl, cat, sub, tier = ssot.classify(ev["direction"], ev["amount_minor"], ev["description"])
                cat = _normalize_expense_category_guard_v35(ev["direction"], cat, ev["description"])
                ev.update({"flow_type": fl, "category": cat, "sub_category": sub, "expense_tier": tier, "sign_was_flipped": False})
                candidates.append(ev)

        if not candidates:
            continue

        candidates.sort(
            key=lambda c: (
                int(c.get("priority", 50)),
                0 if c.get("sign_was_flipped") else 1,
                1 if "[[" in c.get("description", "") else 0,
                1 if (c["amount_minor"] % 100 != 0) else 0,
                len(c.get("description", "")),
            ),
            reverse=True,
        )
        kept: list[dict[str, Any]] = []

        for c in candidates:
            is_dup = is_mirror = False
            c_grp = c.get("source_group") or c["source_id"].split(":", 1)[0]
            matched_ex: Optional[dict[str, Any]] = None

            for ex in kept:
                day_diff = abs((ex["date"] - c["date"]).days)
                amt_diff = abs(ex["amount_minor"] - c["amount_minor"])
                same_ym = (ex["date"].year == c["date"].year and ex["date"].month == c["date"].month)
                ex_grp = ex.get("source_group") or ex["source_id"].split(":", 1)[0]

                if ex["direction"] != c["direction"] and day_diff <= 1 and amt_diff <= 200:
                    tok_e, tok_c = _semantic_tokens(ex["description"] + " " + ex["category"]), _semantic_tokens(c["description"] + " " + c["category"])
                    is_gen = (
                        c["category"] in ("Прочее движение средств", "Повседневные траты")
                        or ex["category"] in ("Прочее движение средств", "Повседневные траты")
                        or ex.get("source_group") in ("salary", "pension")
                        or bool(tok_e.intersection(tok_c))
                    )
                    if is_gen and "возврат" not in c["description"].lower():
                        is_dup = is_mirror = True
                        matched_ex = ex
                        break

                if ex["direction"] != c["direction"]:
                    continue

                if day_diff == 0 and amt_diff <= 200:
                    if ex_grp != c_grp or _strip_wikilinks(ex["description"]).lower() == _strip_wikilinks(c["description"]).lower() or bool(_semantic_tokens(ex["description"]).intersection(_semantic_tokens(c["description"]))):
                        is_dup = True
                        matched_ex = ex
                        break

                if 1 <= day_diff <= 3 and amt_diff <= 200 and ex_grp != c_grp:
                    tok_e, tok_c = _semantic_tokens(ex["description"] + " " + ex["category"]), _semantic_tokens(c["description"] + " " + c["category"])
                    if (
                        (ex["flow_type"] in ("transfer", "refund") and c["flow_type"] in ("transfer", "refund"))
                        or (ex["flow_type"] == "income_active" and c["flow_type"] == "income_active")
                        or (ex.get("sub_category") and ex.get("sub_category") == c.get("sub_category"))
                        or bool(tok_e.intersection(tok_c))
                    ):
                        is_dup = True
                        matched_ex = ex
                        break

                if same_ym and ex.get("sub_category") and ex.get("sub_category") == c.get("sub_category"):
                    sub = ex["sub_category"]
                    if sub == "pension" and not (c["date"].month == 12 and "январ" in c["description"].lower()):
                        is_dup = True
                        matched_ex = ex
                        break
                    if sub in ("combat", "housing") and amt_diff <= 15000:
                        is_dup = True
                        matched_ex = ex
                        break

            if is_dup:
                if matched_ex is not None and not is_mirror:
                    if c["description"].count("[[") > matched_ex["description"].count("[["):
                        matched_ex["description"] = c["description"]
                total_mirrors += 1 if is_mirror else 0
                total_dups += 0 if is_mirror else 1
            else:
                if c.get("from_backup"):
                    total_recovered_bkp += 1
                kept.append(c)

        by_m: dict[int, list[FinancialTx]] = {}
        for c in kept:
            tx_h = hashlib.sha1(f"{c['date'].isoformat()};{c['direction']};{c['amount_minor']};{c['source_id']}".encode("utf-8")).hexdigest()[:12]
            by_m.setdefault(c["date"].month, []).append(FinancialTx(
                tx_id=f"tx_{tx_h}", cash_date=c["date"].isoformat(),
                accrual_ym=c.get("accrual_ym") or c["date"].strftime("%Y-%m"),
                direction=c["direction"], flow_type=c["flow_type"], category=c["category"],
                sub_category=c.get("sub_category", ""), expense_tier=c.get("expense_tier", "base"),
                amount_minor=int(c["amount_minor"]), orig_amount_minor=int(c["amount_minor"]),
                orig_currency=prof.base_currency, status=c.get("status", "confirmed"),
                evidence_level=c.get("evidence_level", "manual_entry"),
                source_id=c["source_id"], description=c["description"] or c["category"],
            ))
            total_canon += 1

        with ssot.lock():
            for m_num in range(12, 0, -1):
                m_list = by_m.get(m_num) or []
                if m_list:
                    _, ch = ssot.write_month_markdown(yr, m_num, m_list, ref_today=today)
                    if ch:
                        total_files += 1

    _export_downstream_ledger_cache(ssot, years)
    _sync_linked_analytics_notes(cfg, today.year, today, ssot)
    _write_audit_report(ssot, today.year, today)

    mig_info = {
        "migrated_at": datetime.now().isoformat(timespec="seconds"), "ssot_version": "v3.3",
        "years_processed": years, "canonical_total": total_canon,
        "recovered_from_backups": total_recovered_bkp,
        "mirror_duplicates_removed": total_mirrors, "regular_duplicates_removed": total_dups,
        "signs_fixed": total_signs, "noise_tasks_dropped": total_noise, "files_cleaned_and_written": total_files,
    }
    atomic_write_text(MIGRATION_FLAG_PATH, json.dumps(mig_info, ensure_ascii=False, indent=2) + "\n")
    return mig_info


def _sync_linked_analytics_notes(cfg: Config, target_year: int, today: date, ssot: MarkdownFinanceSSOT) -> None:
    try:
        from bricks.tg_nav_menu import update_pzgo_salary_monthly_totals
        from bricks.finance_periods_and_debts import refresh_finance_dashboard_offline
        vi_fresh = FullVaultIndex.build(cfg)
        update_pzgo_salary_monthly_totals(cfg, vi_fresh)
        refresh_finance_dashboard_offline(cfg, vi_fresh, ref_date=today)
        _refresh_fin_account_analytics_block(vi_fresh, ssot, target_year, today)
        if today.month == 1 and today.day <= 10:
            _refresh_fin_account_analytics_block(vi_fresh, ssot, target_year - 1, today)
    except Exception as exc:
        log.warning("[SSOT_V35] Ошибка обновления связных заметок: %s", exc)


def _refresh_fin_account_analytics_block(vindex: FullVaultIndex, ssot: MarkdownFinanceSSOT, target_y: int, today: date) -> bool:
    from bricks.storage_paths import TMP_BACKUPS_DIR, ensure_storage_layout
    from lego_core import find_outside_fences, find_section_end

    fin_p = vindex.find_note("Финансовый учет")
    if not fin_p or not fin_p.exists():
        return False
    raw_fin = fin_p.read_text(encoding="utf-8-sig", errors="ignore")
    nl = "\r\n" if "\r\n" in raw_fin else "\n"
    cur = ssot.profile.base_currency
    start_mk, end_mk = f"<!-- AUTO_PERIODIC_FIN_START_{target_y} -->", f"<!-- AUTO_PERIODIC_FIN_END_{target_y} -->"
    sec = [start_mk, f"## 📊 Помесячные и годовые итоги ({target_y}) [SSOT v3.5]"]
    yr_an = ssot.compute_verified_analytics(date(target_y, 1, 1), min(today, date(target_y, 12, 31)))
    if today >= date(target_y + 1, 1, 1) and yr_an["count"] > 0:
        sav = yr_an["true_savings"]
        sr = (sav / yr_an["true_income"] * 100.0) if yr_an["true_income"] > 0 else 0.0
        sec.append(f"🏆 **Итог за {target_y} год (закрыт):** доходы +{fmt_minor(yr_an['true_income'], cur)} / расходы -{fmt_minor(yr_an['net_expense'], cur)} / сбережения {'+' if sav >= 0 else ''}{fmt_minor(sav, cur)} ({sr:.1f}%, опер.: {yr_an['count']})")
    else:
        sec.append(f"– текущий год {target_y} в работе (годовой итог зафиксируется [[01.01.{target_y + 1}]]).")

    month_links: list[str] = []
    for m_num in range(12, 0, -1):
        mp = ssot.month_note_path(target_y, m_num)
        if mp.exists():
            month_links.append(f"[[{mp.stem}{P}{MONTH_NAMES_NOM[m_num]} {target_y}]]")
        next_m = date(target_y + 1, 1, 1) if m_num == 12 else date(target_y, m_num + 1, 1)
        if today < next_m:
            continue
        ma = ssot.compute_verified_analytics(date(target_y, m_num, 1), next_m - timedelta(days=1))
        if ma["count"] <= 0:
            continue
        sav = ma["true_savings"]
        sr = (sav / ma["true_income"] * 100.0) if ma["true_income"] > 0 else 0.0
        lbl = f"[[{mp.stem}{P}{MONTH_NAMES_NOM[m_num]} {target_y}]]" if mp.exists() else f"{MONTH_NAMES_NOM[m_num]} {target_y}"
        sec.append(f"– 📅 {lbl}: доходы +{fmt_minor(ma['true_income'], cur)} / расходы -{fmt_minor(ma['net_expense'], cur)} / баланс {'+' if sav >= 0 else ''}{fmt_minor(sav, cur)} (сбережения {sr:.1f}%, опер.: {ma['count']})")
    sec.append(end_mk)

    block_lf = "\n".join(sec)
    working = raw_fin.replace("\r\n", "\n")

    raw_tx_dump_re = re.compile(r"^\s*(?:[-*•–]\s*)?(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\s+[+\-]\s*\d")
    auto_sum_re = re.compile(
        r"^\s*" + _alt([r"–\s*текущий\s+год\s+\d{4}", r"🏆\s*\*\*Итог\s+за", r"–\s*📅\s*"]),
        flags=re.IGNORECASE,
    )

    # Фаза 1: полностью убираем ВСЕ старые маркерные и немаркированные блоки итогов этого года (сохраняя ручные строки/###)
    rx_mk = re.compile(re.escape(start_mk) + r"[\s\S]*?" + re.escape(end_mk))
    working = rx_mk.sub("", working)

    hdr_rx = re.compile(rf"^(?P<hashes>##)[ \t]+.*Помесячные и годовые итоги\s*\({target_y}\).*$", flags=re.IGNORECASE)
    preserved_all: list[str] = []
    for _ in range(8):
        found_sec = find_outside_fences(working, hdr_rx)
        if not found_sec:
            break
        h_start, h_end, _ = found_sec
        s_end = find_section_end(working, h_end, 2)
        sec_body = working[h_end:s_end]
        in_user_sub = False
        for s_ln in sec_body.splitlines():
            s_st = s_ln.strip()
            if s_st.startswith("### "):
                in_user_sub = True
            if in_user_sub:
                preserved_all.append(s_ln)
                continue
            if not s_st or raw_tx_dump_re.match(s_st) or auto_sum_re.match(s_st):
                continue
            preserved_all.append(s_ln)
        before = working[:h_start].rstrip()
        after = working[s_end:].lstrip("\r\n")
        working = "\n\n".join(p_s for p_s in (before, after) if p_s) + "\n"

    # Фаза 2: ровно ОДНА вставка чистого блока перед «Сводка по месяцам» (идемпотентно: F(F(x)) == F(x))
    user_tail = "\n".join(preserved_all).strip()
    full_ins_blk = (block_lf + "\n\n" + user_tail) if user_tail else block_lf
    lines_t = working.splitlines()
    ins_i = next((i for i, ln in enumerate(lines_t) if "Сводка по месяцам" in ln), len(lines_t))
    working = "\n".join(lines_t[:ins_i] + ["", full_ins_blk, ""] + lines_t[ins_i:]) + "\n"

    # Инвариант разделения слоёв: Витрина != Первичный реестр операций (с No-Loss архивом в _tmp/backups/)
    reg_hdr_rx = re.compile(r"^(?P<hashes>##)[ \t]+.*(?:Реестр операций по датам" + P + r"Первичный реестр операций).*$", flags=re.IGNORECASE)
    found_reg = find_outside_fences(working, reg_hdr_rx)
    if found_reg:
        r_start, r_end, _ = found_reg
        r_sec_end = find_section_end(working, r_end, 2)
        old_reg_chunk = working[r_start:r_sec_end]
        dated_cnt = sum(1 for ln_r in old_reg_chunk.splitlines() if raw_tx_dump_re.match(ln_r))
        if dated_cnt >= 10:
            ensure_storage_layout(BASE_DIR)
            arch_p = TMP_BACKUPS_DIR / "legacy_fin_registry_archive.md"
            if not arch_p.exists():
                arch_p.write_text(old_reg_chunk.rstrip() + "\n", encoding="utf-8", newline="\n")
        links_str = ", ".join(month_links) if month_links else "месячные книги не найдены"
        pointer_blk = "\n".join([
            "## 🧾 Первичный реестр операций (Единый SSOT)",
            "– первичные операции по датам ведутся строго в ежемесячных книгах: [[Ежемесячный контроль движения средств]] (дублирование сырого реестра в витрине отключено).",
            f"– книги {target_y} года: {links_str}",
        ])
        r_before = working[:r_start].rstrip()
        r_after = working[r_sec_end:].lstrip("\r\n")
        working = "\n\n".join(p_s for p_s in (r_before, pointer_blk, r_after) if p_s) + "\n"

    working = re.sub(r"\n{3,}", "\n\n", working).rstrip() + "\n"
    upd = working.replace("\n", nl)
    if upd == raw_fin:
        return False
    backup_file(fin_p, tag="ssot_v35_layered_fin_view")
    atomic_write_text(fin_p, upd)
    return True


def _write_audit_report(ssot: MarkdownFinanceSSOT, target_y: int, today: date) -> None:
    cur = ssot.profile.base_currency
    lines = [
        f"# Системный аудит Markdown-First SSOT v3.3 ({datetime.now().strftime('%d.%m.%Y %H:%M')})", "",
        "- Первичный массив: `Ежемесячный контроль движения средств.md` -> `Движение финансов` (чистый Markdown + кликабельные [[вики-ссылки]], 0 скрытых тегов)",
        "- Выносной индекс: `handoff/finance_meta_index.json`",
        f"- Профиль: `handoff/finance_profile.json` (`{ssot.profile.operator_id}`, правил: {len(ssot.profile.rules)})", "",
        f"## Матрица полноты за {target_y} год",
    ]
    for m_num in range(12, 0, -1):
        m_end = (date(target_y + 1, 1, 1) if m_num == 12 else date(target_y, m_num + 1, 1)) - timedelta(days=1)
        ma = ssot.compute_verified_analytics(date(target_y, m_num, 1), m_end)
        if ma["count"] <= 0:
            continue
        p_sub: dict[str, int] = {}
        for t in ma["txs"]:
            if t.flow_type == "income_passive":
                sk = t.sub_category or "pension"
                p_sub[sk] = p_sub.get(sk, 0) + t.amount_minor
        lines.append(
            f"- {MONTH_NAMES_NOM[m_num]} {target_y}: активный +{fmt_minor(ma['income_active'], cur)}, "
            f"пенсия +{fmt_minor(p_sub.get('pension', 0), cur)}, боевые +{fmt_minor(p_sub.get('combat', 0), cur)}, "
            f"найм +{fmt_minor(p_sub.get('housing', 0), cur)}, расходы -{fmt_minor(ma['net_expense'], cur)} (опер.: {ma['count']})"
        )
    atomic_write_text(AUDIT_REPORT_PATH, "\n".join(lines) + "\n")


def run_full_system_finance_audit(cfg: Config, vindex: FullVaultIndex, apply: bool = True, ref_today: Optional[date] = None) -> dict[str, Any]:
    today = ref_today or date.today()
    if not MIGRATION_FLAG_PATH.exists():
        return migrate_all_periods_to_ssot_v33(cfg, vindex, recover_from_backups=True, ref_today=today)
    ssot = get_ssot(cfg, vindex)
    prof = ssot.profile
    added_samples: list[str] = []
    if apply:
        lb = today - timedelta(days=14)
        recent_txs = ssot.load_verified_range(lb, today, persist_human_edits=True)
        recent_dicts: list[dict[str, Any]] = [
            {
                "date": date.fromisoformat(ex.cash_date),
                "direction": ex.direction,
                "amount_minor": int(ex.amount_minor),
                "flow_type": ex.flow_type,
                "category": ex.category,
                "description": ex.description,
                "source_id": ex.source_id,
                "source_group": f"md_{ex.cash_date[:7]}",
            }
            for ex in recent_txs
        ]

        def _exists_in_recent(cand: dict[str, Any]) -> bool:
            return any(_is_same_fin_tx_v35(ex_d, cand)[0] for ex_d in recent_dicts)

        for it in _parse_salary_note(vindex, prof.salary_note_name)[0]:
            if it["date"] >= lb and not _exists_in_recent(it):
                res = ssot.ingest_to_monthly_ledger(it["date"], "in", f"{it['amount_minor']/100:.2f}", it["description"], it["source_id"], "bank_export", accrual_ym=it["accrual_ym"], explicit_flow="income_active", explicit_category=it["category"], ref_today=today)
                if res.tx:
                    recent_dicts.append(it)
                    added_samples.append(f"{it['date'].strftime('%d.%m.%Y')}: +{fmt_minor(it['amount_minor'], prof.base_currency)}")
        for it in _parse_pension_note(vindex, prof.pension_note_name, prof):
            if it["date"] >= lb and not _exists_in_recent(it):
                res = ssot.ingest_to_monthly_ledger(it["date"], "in", f"{it['amount_minor']/100:.2f}", it["description"], it["source_id"], "bank_export", accrual_ym=it["accrual_ym"], explicit_flow="income_passive", explicit_category=it["category"], ref_today=today)
                if res.tx:
                    recent_dicts.append(it)
                    added_samples.append(f"{it['date'].strftime('%d.%m.%Y')}: +{fmt_minor(it['amount_minor'], prof.base_currency)}")
        for d_off in range(14, -1, -1):
            d_chk = today - timedelta(days=d_off)
            dp = vindex.dated_notes.get(d_chk)
            if not dp or not dp.exists():
                continue
            for ev in _extract_diary_events(d_chk, dp.read_text(encoding="utf-8-sig", errors="ignore")):
                fl, cat, _, _ = ssot.classify(ev["direction"], ev["amount_minor"], ev["description"])
                cat = _normalize_expense_category_guard_v35(ev["direction"], cat, ev["description"])
                ev_full = dict(ev, flow_type=fl, category=cat)
                if not _exists_in_recent(ev_full):
                    res = ssot.ingest_to_monthly_ledger(ev["date"], ev["direction"], f"{ev['amount_minor']/100:.2f}", ev["description"], ev["source_id"], ev["evidence_level"], explicit_flow=fl, explicit_category=cat, ref_today=today)
                    if res.tx:
                        recent_dicts.append(ev_full)
                        added_samples.append(f"{ev['date'].strftime('%d.%m.%Y')}: {'+' if ev['direction']=='in' else '-'}{fmt_minor(ev['amount_minor'], prof.base_currency)}")

        all_active, ledger_written = _export_downstream_ledger_cache(ssot, _discover_all_movement_years(ssot, vindex, today.year))
        _sync_linked_analytics_notes(cfg, today.year, today, ssot)
        _write_audit_report(ssot, today.year, today)
    else:
        all_active, ledger_written = ssot.load_verified_range(date(today.year, 1, 1), today, persist_human_edits=False), False
    return {"ssot_version": "v3.5", "clean_total": len(all_active), "recovered_samples": added_samples, "ledger_written": ledger_written}


def load_canonical_ledger_txs(cfg: Config, vindex: FullVaultIndex, ref_today: Optional[date] = None) -> list[dict[str, Any]]:
    today = ref_today or date.today()
    return [t.to_legacy_ledger_dict() for t in get_ssot(cfg, vindex).load_verified_range(date(today.year - 1, 1, 1), today, persist_human_edits=True)]


def render_ssot_active_income(cfg: Config, vindex: FullVaultIndex, today: date) -> str:
    ssot = get_ssot(cfg, vindex)
    cur = ssot.profile.base_currency
    yr_an = ssot.compute_verified_analytics(date(today.year, 1, 1), today)
    _, sal_months = _parse_salary_note(vindex, ssot.profile.salary_note_name)
    if sal_months:
        main_y = today.year if any(m["year"] == today.year for m in sal_months) else sal_months[0]["year"]
        cur_y = [m for m in sal_months if m["year"] == main_y]
        prev_y = [m for m in sal_months if m["year"] < main_y]
        selected = list(cur_y) + (prev_y[: max(0, 12 - len(cur_y))] if len(cur_y) < 12 else [])
        acc_sum = sum(m["total_minor"] for m in cur_y)
        acc_cnt = sum(1 for m in cur_y if m["total_minor"] > 0)
        lines = [
            f"💼 Активный доход ({today.strftime('%d.%m.%Y')}) [SSOT v3.3]",
            f"• По месяцам начисления ({main_y}): {fmt_minor(acc_sum, cur)} ({acc_cnt} мес., среднее {fmt_minor(acc_sum // acc_cnt if acc_cnt else 0, cur)}/мес.)",
            f"• Кассовые поступления (01.01.{today.year} - {today.strftime('%d.%m.%Y')}): {fmt_minor(yr_an['income_active'], cur)}",
            "", f"Расшифровка по месяцам начисления ({main_y}):",
        ]
        prev_hdr = None
        for m in selected:
            if prev_hdr is not None and m["year"] != prev_hdr:
                lines.extend(["", f"Предыдущий год ({m['year']}):"])
            prev_hdr = m["year"]
            note = f" ({m['accrual_note']})" if m["accrual_note"] else ""
            lines.append(f"– {m['month_nom']} {m['year']} - {fmt_minor(m['total_minor'], cur)}{note}")
        return "\n".join(lines)[:3850]
    by_acc: dict[str, int] = {}
    for t in yr_an["txs"]:
        if t.flow_type == "income_active":
            by_acc[t.accrual_ym] = by_acc.get(t.accrual_ym, 0) + t.amount_minor
    lines = [f"💼 Активный доход ({today.strftime('%d.%m.%Y')}) [SSOT v3.3]", f"• За {today.year} год: {fmt_minor(yr_an['income_active'], cur)}", ""]
    lines.extend(f"– {ym}: +{fmt_minor(by_acc[ym], cur)}" for ym in sorted(by_acc.keys(), reverse=True)[:12])
    return "\n".join(lines)[:3850]


def render_ssot_passive_income(cfg: Config, vindex: FullVaultIndex, today: date) -> str:
    ssot = get_ssot(cfg, vindex)
    cur, today_s = ssot.profile.base_currency, today.strftime(cfg.date_format)
    p_txs = [t for t in ssot.load_verified_range(date(today.year, 1, 1), today) if t.flow_type == "income_passive"]
    if not p_txs:
        return f"🛡️ Пассивный доход ({today_s}) [SSOT v3.3]\n\nПодтвержденных записей пассивного дохода за {today.year} год пока нет."
    by_sub: dict[str, int] = {}
    by_sub_m: dict[str, set[int]] = {}
    by_month: dict[int, dict[str, int]] = {}
    cur_m_tot = 0
    for t in p_txs:
        dt_v, sub = date.fromisoformat(t.cash_date), (t.sub_category or "pension")
        by_sub[sub] = by_sub.get(sub, 0) + t.amount_minor
        by_sub_m.setdefault(sub, set()).add(dt_v.month)
        bm = by_month.setdefault(dt_v.month, {})
        bm[sub] = bm.get(sub, 0) + t.amount_minor
        if dt_v.month == today.month:
            cur_m_tot += t.amount_minor
    labels = ssot.profile.passive_sub_labels
    lines = [
        f"🛡️ Пассивный доход ({today_s}) [SSOT v3.3]",
        "Источник: верифицированный массив «Ежемесячный контроль движения средств»",
        f"• За текущий месяц (01.{today.month:02d} - {today_s}): {fmt_minor(cur_m_tot, cur)}",
        f"• Итого за {today.year} год (01.01.{today.year} - {today_s}): {fmt_minor(sum(by_sub.values()), cur)}",
        "", f"Итоги за {today.year} год (по статьям):",
    ]
    for sk in ("pension", "combat", "housing", "invest", "rent"):
        if by_sub.get(sk, 0) > 0:
            lines.append(f"  – {labels.get(sk, sk)}: {fmt_minor(by_sub[sk], cur)} (отражено в {len(by_sub_m[sk])} мес.)")
    lines.extend(["", f"По месяцам ({today.year}):"])
    s_lbl = {"pension": "пенсия", "combat": "боевые", "housing": "найм", "invest": "инвестиции", "rent": "аренда"}
    for m_num in sorted(by_month.keys(), reverse=True):
        bm = by_month[m_num]
        parts = [f"{s_lbl.get(sk, sk)} {fmt_minor(bm[sk], cur)}" for sk in ("pension", "combat", "housing", "invest", "rent") if bm.get(sk, 0) > 0]
        lines.append(f"– {MONTH_NAMES_NOM[m_num].lower()} {today.year} - {fmt_minor(sum(bm.values()), cur)}" + (f" ({', '.join(parts)})" if parts else ""))
    return "\n".join(lines)[:3850]


def render_ssot_period_cashflow(cfg: Config, vindex: FullVaultIndex, period: str, today: date) -> str:
    ssot = get_ssot(cfg, vindex)
    cur, p = ssot.profile.base_currency, (period or "day").strip().lower()
    if p == "day":
        start_d, end_d, title = today, today, f"📅 Финансы за день ({today.strftime('%d.%m.%Y')}) [SSOT v3.3]"
    elif p == "week":
        start_d, end_d = today - timedelta(days=today.weekday()), today
        title = f"📆 Финансы за неделю ({start_d.strftime('%d.%m.%Y')} - {end_d.strftime('%d.%m.%Y')}) [SSOT v3.3]"
    elif p == "month":
        start_d, end_d = date(today.year, today.month, 1), today
        title = f"🗓️ Финансы за месяц ({start_d.strftime('%d.%m.%Y')} - {end_d.strftime('%d.%m.%Y')}) [SSOT v3.3]"
    else:
        start_d, end_d = date(today.year, 1, 1), today
        title = f"📊 Финансы за год ({start_d.strftime('%d.%m.%Y')} - {end_d.strftime('%d.%m.%Y')}) [SSOT v3.3]"

    day_p = vindex.dated_notes.get(today)
    if day_p and day_p.exists():
        rec_t = ssot.load_verified_range(today - timedelta(days=7), today, persist_human_edits=True)
        rec_dicts = [
            {"date": date.fromisoformat(ex.cash_date), "direction": ex.direction, "amount_minor": int(ex.amount_minor),
             "flow_type": ex.flow_type, "category": ex.category, "description": ex.description,
             "source_id": ex.source_id, "source_group": f"md_{ex.cash_date[:7]}"}
            for ex in rec_t
        ]
        for ev in _extract_diary_events(today, day_p.read_text(encoding="utf-8-sig", errors="ignore")):
            fl, cat, _, _ = ssot.classify(ev["direction"], ev["amount_minor"], ev["description"])
            cat = _normalize_expense_category_guard_v35(ev["direction"], cat, ev["description"])
            ev_full = dict(ev, flow_type=fl, category=cat)
            if not any(_is_same_fin_tx_v35(ex_d, ev_full)[0] for ex_d in rec_dicts):
                res = ssot.ingest_to_monthly_ledger(ev["date"], ev["direction"], f"{ev['amount_minor']/100:.2f}", ev["description"], ev["source_id"], ev["evidence_level"], explicit_flow=fl, explicit_category=cat, ref_today=today)
                if res.tx:
                    rec_dicts.append(ev_full)

    an = ssot.compute_verified_analytics(start_d, end_d)
    ops: list[FinancialTx] = an["txs"]
    lines = [title, f"• Доходы (активный + пассивный): +{fmt_minor(an['true_income'], cur)}"]
    if an["refunds"] > 0 or an["transfers_in"] > 0:
        lines.append(f"• Возвраты и прочие поступления: +{fmt_minor(an['refunds'] + an['transfers_in'], cur)}")
    lines.append(f"• Расходы (чистые): -{fmt_minor(an['net_expense'], cur)}")
    if an["transfers_out"] > 0:
        lines.append(f"• Переводы / выдано в долг: -{fmt_minor(an['transfers_out'], cur)}")
    lines.append(f"• Чистое движение (баланс): {'+' if an['net_cashflow'] >= 0 else ''}{fmt_minor(an['net_cashflow'], cur)} (операций: {an['count']})")
    if an["estimated_count"] > 0:
        lines.append(f"• Из них примерных оценок (~, ждут чек/выписку): {an['estimated_count']}")
    hitl_q = ssot.load_hitl_queue()
    if hitl_q:
        lines.append(f"• ⚠️ Спорных сверок в очереди HITL: {len(hitl_q)}")

    if p == "day":
        lines.append("")
        if ops:
            lines.append("Все движения за день:")
            for o in ops:
                tg_desc = clean_for_telegram(o.description, max_len=140)
                lines.append(f"  – {'~' if o.status=='estimated' else ''}{'+' if o.direction=='in' else '-'}{fmt_minor(o.amount_minor, cur)} ({o.category}: {tg_desc})")
        else:
            lines.append("Движений денежных средств за сегодня пока не зафиксировано.")
    elif p in ("week", "month"):
        if an["exp_by_cat"]:
            lines.extend(["", f"Расходы по категориям ({start_d.strftime('%d.%m')} - {end_d.strftime('%d.%m')}):"])
            lines.extend(f"  – {ck}: -{fmt_minor(cv, cur)}" for ck, cv in sorted(an["exp_by_cat"].items(), key=lambda kv: -kv[1]) if cv > 0)
        if ops:
            lines.extend(["", f"Все операции периода ({start_d.strftime('%d.%m.%Y')} - {end_d.strftime('%d.%m.%Y')}, всего {len(ops)}):"])
            cur_len = sum(len(x) + 1 for x in lines)
            for shown, o in enumerate(ops):
                row = f"  – {date.fromisoformat(o.cash_date).strftime('%d.%m')}: {'~' if o.status=='estimated' else ''}{'+' if o.direction=='in' else '-'}{fmt_minor(o.amount_minor, cur)} ({o.category})"
                if cur_len + len(row) + 95 > 3850:
                    lines.append(f"  … и ещё {len(ops) - shown} ранних операций с {start_d.strftime('%d.%m.%Y')} (все учтены в итогах)")
                    break
                lines.append(row)
                cur_len += len(row) + 1
    else:
        by_m: dict[int, list[int]] = {}
        for o in ops:
            pair = by_m.setdefault(int(o.cash_date[5:7]), [0, 0, 0])
            if o.flow_type in ("income_active", "income_passive"): pair[0] += o.amount_minor
            elif o.direction == "in": pair[1] += o.amount_minor
            else: pair[2] += o.amount_minor
        if by_m:
            lines.extend(["", f"Помесячная динамика ({today.year}, на {today.strftime('%d.%m.%Y')}):"])
            for m_num in sorted(by_m.keys(), reverse=True):
                mi, mo_in, me = by_m[m_num]
                mb = mi + mo_in - me
                ex_s = f" (+возвр. {fmt_minor(mo_in, cur)})" if mo_in > 0 else ""
                lines.append(f"  – {MONTH_NAMES_NOM[m_num].lower()}: +{fmt_minor(mi, cur)}{ex_s} / -{fmt_minor(me, cur)} (итог {'+' if mb >= 0 else ''}{fmt_minor(mb, cur)})")
        if an["exp_by_cat"]:
            lines.extend(["", "Крупнейшие категории расходов за год:"])
            lines.extend(f"  – {ck}: -{fmt_minor(cv, cur)}" for ck, cv in sorted(an["exp_by_cat"].items(), key=lambda kv: -kv[1])[:8] if cv > 0)
    return "\n".join(lines)[:3900]

def reconcile_all_months_ssot(
    cfg: Config,
    vindex: FullVaultIndex,
    full_year: bool = False,
    ref_today: Optional[date] = None,
    dry_run: bool = False,
    stop_loss_min_txs: int = 5,
) -> dict[str, Any]:
    """Единая систематизация активных месяцев по шаблону SSOT v3.5 (с поддержкой dry_run и Stop-Loss)."""
    today = ref_today or date.today()
    ssot = get_ssot(cfg, vindex)
    target_yms: list[tuple[int, int]] = []

    if full_year:
        years_scan = [today.year]
        if today.month == 1 and today.day <= 10:
            years_scan.append(today.year - 1)
        for yr in sorted(set(years_scan), reverse=True):
            for m_num in range(12, 0, -1):
                if yr == today.year and m_num > today.month:
                    continue
                p_m = ssot.month_note_path(yr, m_num)
                if p_m.exists() or (yr == today.year and m_num == today.month):
                    target_yms.append((yr, m_num))
    else:
        prev_dt = date(today.year, today.month, 1) - timedelta(days=1)
        for yr, m_num in ((today.year, today.month), (prev_dt.year, prev_dt.month)):
            p_m = ssot.month_note_path(yr, m_num)
            if p_m.exists() or (yr == today.year and m_num == today.month):
                target_yms.append((yr, m_num))

    per_month: list[dict[str, Any]] = []
    tot_kept = tot_dups = tot_mirrors = tot_noise = 0
    for yr, m_num in target_yms:
        r = reconcile_month_ssot(
            cfg,
            vindex,
            yr,
            m_num,
            ref_today=today,
            sync_downstream=False,
            dry_run=dry_run,
            stop_loss_min_txs=stop_loss_min_txs,
        )
        per_month.append(r)
        tot_kept += int(r.get("kept_txs", 0))
        tot_dups += int(r.get("dups_removed", 0))
        tot_mirrors += int(r.get("mirrors_removed", 0))
        tot_noise += int(r.get("dropped_noise", 0))

    if not dry_run:
        years = _discover_all_movement_years(ssot, vindex, today.year)
        _export_downstream_ledger_cache(ssot, years)
        _sync_linked_analytics_notes(cfg, today.year, today, ssot)
        _write_audit_report(ssot, today.year, today)

    return {
        "months_processed": len(per_month),
        "total_kept_txs": tot_kept,
        "total_dups": tot_dups,
        "total_mirrors": tot_mirrors,
        "total_noise": tot_noise,
        "dry_run": dry_run,
        "per_month": per_month,
    }

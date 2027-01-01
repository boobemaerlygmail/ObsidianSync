from __future__ import annotations

import calendar
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from lego_core import (
    MONTHS_RU,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    log,
    parse_note_date,
    split_frontmatter,
)

# ==============================================================================
# FINANCE_PERIODS_AND_DEBTS_V1 (0 запросов Gemini)
# 1) Единый расчет долгов и обязательств:
#    - долги физлицам из [[долг]] (единая сумма, автоучет аннулирований и остатков + корректировки оператора)
#    - обязательства банкам/юрлицам строго по действующим открытым ИП ФССП (с защитой от двойного счета)
#    - кредитная нагрузка = 0% (если нет действующих банковских кредитных платежей)
# 2) Автоматические сводные финансовые итоги (неделя / месяц / год) по ВСЕМ денежным массивам Vault
#    с защитным маркером "📊 Итог за " против двойного счета и 100% кликабельными датами [[дд.мм.гггг]]
# ==============================================================================

SUMMARY_MARKER = "📊 Итог за "
HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
OBLIGATIONS_STATE_PATH = HANDOFF_DIR / "obligations_state.json"
FSSP_LEDGER_PATH = HANDOFF_DIR / "fssp_ledger.json"
FIN_LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"

MONTHS_PREP = {
    1: "январе",
    2: "феврале",
    3: "марте",
    4: "апреле",
    5: "мае",
    6: "июне",
    7: "июле",
    8: "августе",
    9: "сентябре",
    10: "октябре",
    11: "ноябре",
    12: "декабре",
}
MONTHS_GEN = {
    1: "январь",
    2: "февраль",
    3: "март",
    4: "апрель",
    5: "май",
    6: "июнь",
    7: "июль",
    8: "август",
    9: "сентябрь",
    10: "октябрь",
    11: "ноябрь",
    12: "декабрь",
}

DATE_IN_LINE_RE = re.compile(r"\[\[(\d{2}\.\d{2}\.\d{4})\s*\]\]|\b(\d{2}\.\d{2}\.\d{4})\b")
SIGNED_RUB_RE = re.compile(r"(?<!\d)([+\-])\s*((?:\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|р\.)", flags=re.IGNORECASE)
UNSIGNED_RUB_RE = re.compile(r"\b((?:\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|р\.)", flags=re.IGNORECASE)
LITERS_RE = re.compile(r"\b(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:с\s+копейками\s+)?(?:л\.|литр\w*|л\b)", flags=re.IGNORECASE)
MILEAGE_RE = re.compile(r"пробег\w*[^0-9]{0,18}(\d{3}\s?\d{3})\s*км", flags=re.IGNORECASE)

BANK_SECTION_STOP_RE = re.compile(r"^(?:итого\s*:|\[\[(?:сбер|втб|тинькофф|т-банк|газпромбанк|альфа))", flags=re.IGNORECASE)
CANCELLED_DEBT_RE = re.compile(r"(?:аннулировал\w*\s+долг|долг\s+аннулирован|долг\s+списан|полностью\s+(?:закрыл|закрыт|вернул|погашен))", flags=re.IGNORECASE)
REMAINING_DEBT_RE = re.compile(r"(?:остался\s+должен|остаток\s+долга|осталось\s+вернуть)\s*[:\-–]?\s*(\d{1,3}(?:\s?\d{3})*(?:[.,]\d{1,2})?)", flags=re.IGNORECASE)
GOSUSLUGI_TOTAL_RE = re.compile(
    r"госуслуг\w*[^.\n]{0,80}(?:осталось|действу\w*)\s+[^.\n]{0,40}общую\s+сумму\s+(\d{1,3}(?:\s?\d{3})*(?:[.,]\d{1,2})?)\s*(?:руб\.?|₽|р\.)",
    flags=re.IGNORECASE,
)

EXCLUDED_FIN_STEM_RE = re.compile(
    r"(?:^анализ\s|^итоги\s|^неделя\s+с\s|^план\s+на\s|закупк|возможные\s+заказчики|жалоба|алгоритм|иск\b|субсиди|фссп|исполнительные\s+производства|^№\s*\d|проверка\s+зарплаты|^долг|мои\s+долги|контроль\s+и\s+отложенные|требуется\s+сделать\s+в\s+машине)",
    flags=re.IGNORECASE,
)
EXCLUDED_FIN_DIRS = {"дневник", "отчеты", "анализ", "архив", "шаблоны", "промпты", "харада", "связи", "право", "регистрационные", ".obsidian", ".trash", "пароли"}


def _fmt_rub(val: float) -> str:
    return f"{round(float(val or 0.0)):,} руб.".replace(",", " ")


def _parse_num(raw: str) -> float:
    try:
        return float((raw or "").replace(" ", "").replace("\u00a0", "").replace(",", "."))
    except ValueError:
        return 0.0


def load_obligations_overrides() -> dict:
    if not OBLIGATIONS_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(OBLIGATIONS_STATE_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_obligations_overrides(data: dict) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(OBLIGATIONS_STATE_PATH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def parse_personal_debts_from_note(cfg: Config, vindex: FullVaultIndex) -> tuple[float, list[tuple[str, float]], list[str]]:
    dolg_p = vindex.find_note("долг")
    if not dolg_p or not dolg_p.exists():
        return 0.0, [], []

    _, body = split_frontmatter(dolg_p.read_text(encoding="utf-8-sig", errors="ignore"))
    lines = body.splitlines()
    entries: list[tuple[str, float, bool]] = []
    notes: list[str] = []

    for raw_ln in lines:
        st = raw_ln.strip()
        if not st:
            continue
        if BANK_SECTION_STOP_RE.match(st):
            break

        if re.match(r"^(?:\[\[\d{2}\.\d{2}\.\d{4}\]\]|\d{2}\.\d{2}\.\d{4}|к сожалению|договоренностей)", st, flags=re.I):
            if entries:
                prev_name, prev_amt, prev_act = entries[-1]
                if CANCELLED_DEBT_RE.search(st):
                    entries[-1] = (prev_name, 0.0, False)
                    notes.append(f"{prev_name}: аннулирован/закрыт")
                else:
                    m_rem = REMAINING_DEBT_RE.search(st)
                    if m_rem:
                        entries[-1] = (prev_name, _parse_num(m_rem.group(1)), True)
            continue

        m_rem = REMAINING_DEBT_RE.search(st)
        m_amt = UNSIGNED_RUB_RE.search(st)
        if not m_amt and not m_rem:
            continue
        amt = _parse_num(m_rem.group(1)) if m_rem else _parse_num(m_amt.group(1))
        if amt <= 0:
            continue
        plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), st)
        name_part = re.split(r"\s*[-–]\s*\d|\s+\d", plain, maxsplit=1)[0].strip(" -–:.,")
        is_cancelled = bool(CANCELLED_DEBT_RE.search(st))
        if is_cancelled:
            entries.append((name_part or f"позиция #{len(entries) + 1}", 0.0, False))
            notes.append(f"{name_part}: закрыт")
        else:
            entries.append((name_part or f"позиция #{len(entries) + 1}", amt, True))

    active_items = [(n, a) for n, a, act in entries if act and a > 0]
    total_personal = sum(a for _, a in active_items)
    return total_personal, active_items, notes


def parse_active_fssp_obligations(cfg: Config, vindex: FullVaultIndex) -> tuple[float, int, str]:
    ov = load_obligations_overrides()
    if ov.get("fssp_total_rub") is not None:
        return (
            float(ov["fssp_total_rub"]),
            int(ov.get("fssp_active_count") or 0),
            f"уточнено оператором {ov.get('fssp_updated') or ''}".strip(),
        )

    fssp_p = vindex.find_note("ФССП")
    if fssp_p and fssp_p.exists():
        raw_f = fssp_p.read_text(encoding="utf-8-sig", errors="ignore")
        best_dt: date | None = None
        best_amt: float = 0.0
        best_cnt: int = 0
        for ln in raw_f.splitlines():
            m_g = GOSUSLUGI_TOTAL_RE.search(ln)
            if not m_g:
                continue
            amt_v = _parse_num(m_g.group(1))
            if amt_v <= 0:
                continue
            m_d = DATE_IN_LINE_RE.search(ln)
            dt_v = parse_note_date((m_d.group(1) or m_d.group(2)) if m_d else "", cfg.date_format) or date(2000, 1, 1)
            m_c = re.search(r"(?:осталось\s+(?:только\s+)?)(\d{1,2})\s+начислен", ln, flags=re.I)
            cnt_v = int(m_c.group(1)) if m_c else 0
            if best_dt is None or dt_v >= best_dt:
                best_dt = dt_v
                best_amt = amt_v
                best_cnt = cnt_v
        if best_amt > 0 and best_dt is not None:
            return best_amt, best_cnt, f"действующие начисления ФССП/Госуслуги на [[{best_dt.strftime(cfg.date_format)}]]"

    if FSSP_LEDGER_PATH.exists():
        try:
            fdata = json.loads(FSSP_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases = fdata.get("cases") if isinstance(fdata, dict) else []
            if isinstance(cases, dict):
                cases = list(cases.values())
            active_personal = [
                c for c in (cases or [])
                if isinstance(c, dict)
                and str(c.get("debtor_role") or c.get("role") or "personal") != "third_party"
                and any(k in str(c.get("status") or "").lower() for k in ("актив", "действ"))
            ]
            unique_amts: set[int] = set()
            total_f = 0.0
            for c in active_personal:
                a = float(c.get("amount_rub") or c.get("amount") or c.get("debt") or 0.0)
                if a > 0 and round(a) not in unique_amts:
                    unique_amts.add(round(a))
                    total_f += a
            return total_f, len(active_personal), "реестр fssp_ledger.json (действующие личные ИП)"
        except Exception as exc:
            log.warning("[OBLIGATIONS] Ошибка чтения fssp_ledger.json: %s", exc)

    return 0.0, 0, "нет действующих открытых ИП ФССП"


def compute_obligations_summary(cfg: Config, vindex: FullVaultIndex) -> dict:
    ov = load_obligations_overrides()
    pers_base, pers_items, pers_notes = parse_personal_debts_from_note(cfg, vindex)
    if ov.get("personal_total_rub") is not None:
        pers_total = float(ov["personal_total_rub"])
        pers_src = f"скорректировано оператором {ov.get('personal_updated') or ''}".strip()
    else:
        pers_delta = float(ov.get("personal_delta_rub") or 0.0)
        pers_total = max(0.0, pers_base + pers_delta)
        pers_src = "массив [[долг]]" + (f" (корректировка оператора: {pers_delta:+,.0f} руб.)".replace(",", " ") if pers_delta else "")

    fssp_total, fssp_cnt, fssp_src = parse_active_fssp_obligations(cfg, vindex)
    total_obligations = pers_total + fssp_total

    return {
        "personal_debts_rub": pers_total,
        "personal_items_count": len(pers_items),
        "personal_source": pers_src,
        "personal_notes": pers_notes,
        "fssp_obligations_rub": fssp_total,
        "fssp_active_count": fssp_cnt,
        "fssp_source": fssp_src,
        "total_obligations_rub": total_obligations,
        "credit_load_pct": 0.0,
    }


def apply_operator_debt_command(cfg: Config, vindex: FullVaultIndex, raw_arg: str, day: date | None = None) -> tuple[bool, str]:
    eff_d = day or date.today()
    d_link = f"[[{eff_d.strftime(cfg.date_format)}]]"
    arg = (raw_arg or "").strip()

    if not arg:
        ob = compute_obligations_summary(cfg, vindex)
        return True, (
            f"📉 Финансовые обязательства на {eff_d.strftime(cfg.date_format)}:\n"
            f"– долги физическим лицам (единая сумма): {_fmt_rub(ob['personal_debts_rub'])} ({ob['personal_items_count']} поз., источник: {ob['personal_source']})\n"
            f"– обязательства перед банками/юрлицами (ФССП): {_fmt_rub(ob['fssp_obligations_rub'])} ({ob['fssp_source']})\n"
            f"– итого финансовые обязательства: {_fmt_rub(ob['total_obligations_rub'])}\n"
            f"– кредитная нагрузка: 0% (действующих банковских кредитов нет)\n\n"
            "Команды корректировки:\n"
            "– /debt физ -30000 возврат Першко\n"
            "– /debt физ 4845000\n"
            "– /debt фссп 2914322 3\n"
            "– /debt сброс"
        )

    ov = load_obligations_overrides()
    low = arg.lower()

    if low in ("сброс", "reset"):
        save_obligations_overrides({})
        ob = compute_obligations_summary(cfg, vindex)
        return True, f"✅ Ручные корректировки сброшены. Итого обязательства: {_fmt_rub(ob['total_obligations_rub'])} (физлица: {_fmt_rub(ob['personal_debts_rub'])}, ФССП: {_fmt_rub(ob['fssp_obligations_rub'])})."

    m_fssp = re.match(r"^(?:фссп|fssp|банки)\s+(\d[\d\s.,]*)(?:\s+(\d+))?", arg, flags=re.I)
    if m_fssp:
        amt = _parse_num(m_fssp.group(1))
        cnt = int(m_fssp.group(2)) if m_fssp.group(2) else 0
        ov["fssp_total_rub"] = amt
        ov["fssp_active_count"] = cnt
        ov["fssp_updated"] = d_link
        save_obligations_overrides(ov)
        ob = compute_obligations_summary(cfg, vindex)
        return True, f"✅ Обязательства ФССП обновлены: {_fmt_rub(amt)}. Итого обязательства: {_fmt_rub(ob['total_obligations_rub'])}."

    m_pers = re.match(r"^(?:физ|люди|долг|personal)\s+([+\-]?)(\d[\d\s.,]*)(?:\s+(.*))?$", arg, flags=re.I)
    if m_pers:
        sign, num_s, comment = m_pers.group(1), m_pers.group(2), (m_pers.group(3) or "").strip()
        val = _parse_num(num_s)
        if sign in ("+", "-"):
            delta = val if sign == "+" else -val
            if ov.get("personal_total_rub") is not None:
                ov["personal_total_rub"] = max(0.0, float(ov["personal_total_rub"]) + delta)
            else:
                ov["personal_delta_rub"] = float(ov.get("personal_delta_rub") or 0.0) + delta
            ov["personal_updated"] = d_link
            save_obligations_overrides(ov)
            dolg_p = vindex.find_note("долг")
            if dolg_p and dolg_p.exists():
                raw_d = dolg_p.read_text(encoding="utf-8-sig", errors="ignore")
                note_ln = f"{d_link} Корректировка долгов физлицам: {sign}{_fmt_rub(val)}" + (f" ({comment})" if comment else "")
                backup_file(dolg_p, tag="debt_adj")
                atomic_write_text(dolg_p, raw_d.rstrip() + "\n" + note_ln + "\n")
        else:
            ov["personal_total_rub"] = max(0.0, val)
            ov.pop("personal_delta_rub", None)
            ov["personal_updated"] = d_link
            save_obligations_overrides(ov)
        ob = compute_obligations_summary(cfg, vindex)
        return True, f"✅ Долги физлицам обновлены: {_fmt_rub(ob['personal_debts_rub'])}. Итого обязательства: {_fmt_rub(ob['total_obligations_rub'])}."

    return False, "Неверный формат команды. Примеры: /debt, /debt физ -30000 возврат, /debt фссп 2914322 3, /debt сброс"


def _period_bounds(period: str, ref_date: date) -> tuple[date, date, str, str]:
    if period == "week":
        mon = ref_date - timedelta(days=ref_date.weekday())
        sun = mon + timedelta(days=6)
        lbl = f"неделю ([[{mon.strftime('%d.%m.%Y')}]] - [[{sun.strftime('%d.%m.%Y')}]])"
        tag = f"week:{mon.isoformat()}"
        return mon, sun, lbl, tag
    if period == "month":
        last_dom = calendar.monthrange(ref_date.year, ref_date.month)[1]
        d1, d2 = date(ref_date.year, ref_date.month, 1), date(ref_date.year, ref_date.month, last_dom)
        lbl = f"{MONTHS_GEN[ref_date.month]} {ref_date.year} ([[{d1.strftime('%d.%m.%Y')}]] - [[{d2.strftime('%d.%m.%Y')}]])"
        tag = f"month:{ref_date.year:04d}-{ref_date.month:02d}"
        return d1, d2, lbl, tag
    d1, d2 = date(ref_date.year, 1, 1), date(ref_date.year, 12, 31)
    lbl = f"{ref_date.year} год ([[{d1.strftime('%d.%m.%Y')}]] - [[{d2.strftime('%d.%m.%Y')}]])"
    tag = f"year:{ref_date.year:04d}"
    return d1, d2, lbl, tag


def discover_financial_storage_notes(cfg: Config, vindex: FullVaultIndex) -> list[Path]:
    must_stems = ("Зарплата на ПЗГО", "Бенз", "машин")  # SSOT_V54_FPD_CLEAN_STORAGES
    chosen: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path | None) -> None:
        if p and p.exists():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                chosen.append(p)

    for st in must_stems:
        _add(vindex.find_note(st))

    for _, md in vindex.regular_notes:
        st_low = md.stem.strip().lower()
        if st_low == "финансовый учет":
            continue
        if EXCLUDED_FIN_STEM_RE.search(st_low):
            continue
        is_monthly_fin = bool(re.match(r"^(?:движение\s+(?:финансов|средств)|расходы)\s+в\s+", st_low))
        low_parts = {pt.lower() for pt in md.parts}
        if (low_parts & EXCLUDED_FIN_DIRS) and not is_monthly_fin:
            continue
        if re.match(r"^\d{2}\.\d{2}\.\d{4}\b", md.stem) or "парол" in st_low:
            continue
        if is_monthly_fin:
            _add(md)
            continue
        try:
            _, body = split_frontmatter(md.read_text(encoding="utf-8-sig", errors="ignore"))
        except OSError:
            continue
        dated_money = 0
        for ln in body.splitlines():
            if SUMMARY_MARKER in ln:
                continue
            if DATE_IN_LINE_RE.search(ln) and (SIGNED_RUB_RE.search(ln) or UNSIGNED_RUB_RE.search(ln)):
                dated_money += 1
                if dated_money >= 4:
                    _add(md)
                    break
    # FIN_PERIODS_ACCURACY_V13: дедупликация дублей имени с предупреждением в лог
    by_stem_best: dict[str, Path] = {}
    for p in chosen:
        k = p.stem.strip().lower()
        prev = by_stem_best.get(k)
        if prev is None:
            by_stem_best[k] = p
        else:
            log.warning("[FIN_PERIOD_SUMMARY] Обнаружен дубль финансового файла '%s': %s vs %s (выбран более крупный)", p.stem, prev, p)
            if p.stat().st_size > prev.stat().st_size:
                by_stem_best[k] = p
    return list(by_stem_best.values())
ACTUAL_LITERS_RE = re.compile(r"(?:фактически\s+вошл\w*|вошл\w*|залит\w*|залил\w*)\s*[:\-–]?\s*(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:с\s+копейками\s+)?(?:л\.|литр\w*|л\b)", flags=re.IGNORECASE)
RESERVE_LITERS_RE = re.compile(r"(?:в\s+запасе|канистр\w*\s+остал\w*|остат\w*\s+бенз)[^.\n]{0,35}", flags=re.IGNORECASE)
LEAD_DATE_SEP_RE = re.compile(r"^\s*(?:[-*•–]|\d+\.)?\s*(?:\[\[\d{2}\.\d{2}\.\d{4}\s*\]\]|\d{2}\.\d{2}\.\d{4})\s*(?:(?:[-–]\s+|: ?))?")
SALARY_NUM_RE = re.compile(r"^\+?((?:\d{1,3}(?:[\s\u00a0]\d{3})+|\d{4,7})(?:[.,]\d{1,2})?)(?:\s*(?:руб\.?|₽|р\.)|\b)", flags=re.IGNORECASE)


def _compute_note_period_stats(note_path: Path, body: str, d_start: date, d_end: date, date_fmt: str = '%d.%m.%Y') -> dict:
    st_low = note_path.stem.strip().lower()
    # SSOT_V53_FPD_WHITELIST: итоги разрешены ТОЛЬКО в профильных авто-хранилищах (Бенз, машин)
    if st_low not in ("бенз", "машин", "савчука"):
        return {"ops": 0, "income": 0.0, "expense": 0.0, "net": 0.0, "liters": 0.0, "km_delta": 0, "km_max": 0}
    is_income_note = st_low == "зарплата на пзго"
    is_fuel_note = st_low == "бенз"
    is_car_note = st_low == "машин"
    is_expense_only_car = st_low in ("бенз", "машин")

    income_sum = 0.0
    expense_sum = 0.0
    ops_count = 0
    liters_sum = 0.0
    mileages: list[int] = []

    fuel_paid_with_liters_dates: set[date] = set()
    if is_fuel_note:
        for ln in body.splitlines():
            if not ln.strip() or SUMMARY_MARKER in ln:
                continue
            m_d = DATE_IN_LINE_RE.search(ln)
            if not m_d:
                continue
            dt0 = parse_note_date(m_d.group(1) or m_d.group(2), date_fmt)
            if dt0 is None or not (d_start <= dt0 <= d_end):
                continue
            ln0_clean = RESERVE_LITERS_RE.sub("", LEAD_DATE_SEP_RE.sub("", ln).strip())
            has_m0 = bool(SIGNED_RUB_RE.search(ln0_clean) or UNSIGNED_RUB_RE.search(ln0_clean))
            has_l0 = bool(ACTUAL_LITERS_RE.search(ln0_clean) or LITERS_RE.search(ln0_clean))
            if has_m0 and has_l0:
                fuel_paid_with_liters_dates.add(dt0)

    for ln in body.splitlines():
        if not ln.strip() or SUMMARY_MARKER in ln:
            continue
        m_d = DATE_IN_LINE_RE.search(ln)
        if not m_d:
            continue
        dt = parse_note_date(m_d.group(1) or m_d.group(2), date_fmt)
        if dt is None or not (d_start <= dt <= d_end):
            continue

        if is_expense_only_car and re.search(r"\b(?:отпускн\w*|зарплат\w*|аванс\w*|пенси\w*|кредит\w*|ип\s*№)\b", ln, flags=re.I):
            continue

        tail = LEAD_DATE_SEP_RE.sub("", ln).strip()

        if is_fuel_note or is_car_note:
            for mm in MILEAGE_RE.finditer(tail):
                try:
                    mileages.append(int(mm.group(1).replace(" ", "")))
                except ValueError:
                    pass

        has_money = bool(SIGNED_RUB_RE.search(tail) or UNSIGNED_RUB_RE.search(tail))
        if is_fuel_note:
            if (not has_money) and (dt in fuel_paid_with_liters_dates):
                continue
            ln_no_res = RESERVE_LITERS_RE.sub("", tail)
            m_act = ACTUAL_LITERS_RE.search(ln_no_res)
            if m_act:
                liters_sum += _parse_num(m_act.group(1))
            else:
                ml = LITERS_RE.search(ln_no_res)
                if ml:
                    liters_sum += _parse_num(ml.group(1))

        if is_income_note:
            m_sal = SALARY_NUM_RE.match(tail) or SIGNED_RUB_RE.search(tail) or UNSIGNED_RUB_RE.search(tail)
            if m_sal:
                val_s = m_sal.group(2) if m_sal.lastindex and m_sal.lastindex >= 2 else m_sal.group(1)
                v = _parse_num(val_s)
                if v >= 500:
                    income_sum += v
                    ops_count += 1
            continue

        signed = SIGNED_RUB_RE.findall(tail)
        if signed:
            for sgn, val_s in signed:
                v = _parse_num(val_s)
                if v <= 0:
                    continue
                if sgn == "+":
                    if (not is_expense_only_car) or re.search(r'возврат', tail, flags=re.I):
                        income_sum += v
                        ops_count += 1
                else:
                    expense_sum += v
                    ops_count += 1
        else:
            ln_clean_u = re.sub(r"\b\d+(?:[.,]\d+)?\s*руб\.?\s*/\s*л\w*", "", tail, flags=re.I)
            m_u = UNSIGNED_RUB_RE.search(ln_clean_u)
            if m_u:
                v = _parse_num(m_u.group(1))
                if v > 0:
                    if (not is_expense_only_car) and re.search(r"(?:получил|поступил|возврат|перевел\s+мне|доход|преми|пенси|аванс)", tail, flags=re.I):
                        income_sum += v
                    else:
                        expense_sum += v
                    ops_count += 1

    km_delta = (max(mileages) - min(mileages)) if len(mileages) >= 2 else 0
    return {
        "ops": ops_count,
        "income": income_sum,
        "expense": expense_sum,
        "net": income_sum - expense_sum,
        "liters": liters_sum,
        "km_delta": km_delta,
        "km_max": max(mileages) if mileages else 0,
    }

def _format_storage_summary_line(note_path: Path, period_label: str, stats: dict) -> str:
    st_low = note_path.stem.strip().lower()
    parts = [f"{SUMMARY_MARKER}{period_label}:"]
    if st_low == "зарплата на пзго":
        # PZGO_DISABLE_PERIOD_SUMMARY_V1: для Зарплата на ПЗГО итоги считаются помесячно ниже выплат (tg_nav_menu)
        return ""
    elif st_low == "бенз":
        seg = f"расходы {_fmt_rub(stats['expense'])}"
        if stats["liters"] > 0:
            seg += f", залито {stats['liters']:.1f} л"
            if stats["expense"] > 0:
                seg += f" (сред. {stats['expense'] / stats['liters']:.2f} руб./л)"
        if stats["km_delta"] > 0:
            seg += ", пробег по заправкам " + f"{stats['km_delta']:,}".replace(",", " ") + " км"
        seg += f" (заправок: {stats['ops']})"
        parts.append(seg)
    elif st_low == "машин":
        seg_bits = []
        if stats["expense"] > 0:
            seg_bits.append(f"расходы {_fmt_rub(stats['expense'])} (операций: {stats['ops']})")
        if stats["km_delta"] > 0:
            seg_bits.append("пробег за период " + f"{stats['km_delta']:,}".replace(",", " ") + " км (макс. " + f"{stats['km_max']:,}".replace(",", " ") + " км)")
        elif stats["km_max"] > 0:
            seg_bits.append("актуальный пробег " + f"{stats['km_max']:,}".replace(",", " ") + " км")
        parts.append(", ".join(seg_bits) if seg_bits else "денежных операций не зафиксировано")
    else:
        seg_bits = []
        if stats["income"] > 0:
            seg_bits.append(f"доходы +{_fmt_rub(stats['income'])}")
        if stats["expense"] > 0:
            seg_bits.append(f"расходы -{_fmt_rub(stats['expense'])}")
        if stats["income"] > 0 and stats["expense"] > 0:
            seg_bits.append(f"баланс {_fmt_rub(stats['net'])}")
        seg_bits.append(f"операций: {stats['ops']}")
        parts.append(", ".join(seg_bits))
    return " ".join(parts)


def _upsert_summary_in_note(note_path: Path, period: str, d_end: date, period_label: str, summary_line: str, dry_run: bool = False) -> bool:
    from bricks.unified_storage import detect_storage_format, insert_year_month_tree_smart, is_leading_hub_link
    from lego_core import ensure_clickable_dates_in_md

    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)
    lines = body.splitlines()
    summary_key = f"{SUMMARY_MARKER}{period_label}:"

    for idx, ln in enumerate(lines):
        if summary_key in ln:
            indent = re.match(r"^([ \t]*)", ln).group(1)
            new_ln = f"{indent}{summary_line}"
            if ln == new_ln:
                return False
            lines[idx] = new_ln
            new_body = "\n".join(lines).rstrip() + "\n"
            if not dry_run:
                backup_file(note_path, tag=f"fin_summary_{period}")
                atomic_write_text(note_path, ensure_clickable_dates_in_md((fm + new_body) if fm else new_body))
            return True

    fmt = detect_storage_format(note_path, body)
    d_end_str = d_end.strftime("%d.%m.%Y")
    if fmt in ("salary_month_block", "flat_prepend"):
        ins = 0
        while ins < len(lines) and (not lines[ins].strip() or is_leading_hub_link(lines[ins])):
            ins += 1
        lines.insert(ins, f"– {summary_line}")
        new_body = "\n".join(lines).rstrip() + "\n"
    else:
        new_body = insert_year_month_tree_smart(body, d_end, d_end_str, summary_line)

    if not dry_run:
        backup_file(note_path, tag=f"fin_summary_{period}")
        atomic_write_text(note_path, ensure_clickable_dates_in_md((fm + new_body) if fm else new_body))
    return True


def close_financial_period_summaries(
    cfg: Config,
    vindex: FullVaultIndex,
    period: str,
    ref_date: date,
    dry_run: bool = False,
) -> list[str]:
    d_start, d_end, period_label, _ = _period_bounds(period, ref_date)
    storages = discover_financial_storage_notes(cfg, vindex)
    updated_notes: list[str] = []

    for note_p in storages:
        st_low = note_p.stem.strip().lower()
        mm = re.match(r"^(?:движение\s+(?:финансов|средств)|расходы)\s+в\s+([а-яё]+)\s+(20\d{2})", st_low)
        if mm:
            m_prep_w = mm.group(1).lower()
            y_v = int(mm.group(2))
            m_v = next((k for k, v in MONTHS_PREP.items() if v == m_prep_w), None)
            if m_v is None:
                continue
            m_first = date(y_v, m_v, 1)
            m_last = date(y_v, m_v, calendar.monthrange(y_v, m_v)[1])
            if d_end < m_first or d_start > m_last or period == "year":
                continue

        try:
            _, body = split_frontmatter(note_p.read_text(encoding="utf-8-sig", errors="ignore"))
        except OSError:
            continue
        stats = _compute_note_period_stats(note_p, body, d_start, d_end, cfg.date_format)
        if stats["ops"] == 0 and stats["km_delta"] == 0:
            continue
        s_line = _format_storage_summary_line(note_p, period_label, stats)
        if not s_line: continue
        if _upsert_summary_in_note(note_p, period, d_end, period_label, s_line, dry_run=dry_run):
            updated_notes.append(f"{note_p.stem}: {s_line}")
            if not dry_run:
                log.info("[FIN_PERIOD_SUMMARY] %s -> %s", note_p.name, s_line[:110])

    if not dry_run:
        try:
            refresh_finance_dashboard_offline(cfg, vindex, ref_date=date.today())
            updated_notes.append("Финансовый учет: обновлен сводный дашборд, обязательства и итоги периодов")
        except Exception as exc:
            log.warning("[FIN_PERIOD_SUMMARY] Ошибка офлайн-обновления Финансовый учет: %s", exc)

    return updated_notes


# SIGNATURE_SAFE_UPSERT_V1: вызов upsert_finance_dashboard строго по inspect.signature (0 догадок о позиционных аргументах)
def refresh_finance_dashboard_offline(cfg: Config, vindex: FullVaultIndex, ref_date: date | None = None) -> dict:
    import inspect
    from bricks.finance_engine import (
        _parse_user_registries,
        _resolve_finance_note_path,
        compute_finance_analytics,
        upsert_finance_dashboard,
    )
    from lego_core import ensure_clickable_dates_in_md

    today = ref_date or date.today()
    if not FIN_LEDGER_PATH.exists():
        return {"updated": False, "reason": "finance_ledger.json не найден"}

    data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
    txs = list(data.get("transactions") or [])
    fin_p = _resolve_finance_note_path(cfg, vindex)
    existing_raw = fin_p.read_text(encoding="utf-8-sig", errors="ignore") if fin_p.exists() else ""
    user_reg_block, user_totals = _parse_user_registries(existing_raw)

    analytics = compute_finance_analytics(txs, user_totals, ref_date=today, cfg=cfg, vindex=vindex)

    sig = inspect.signature(upsert_finance_dashboard)
    pool = {
        "cfg": cfg,
        "config": cfg,
        "vindex": vindex,
        "vi": vindex,
        "fin_path": fin_p,
        "fin_p": fin_p,
        "note_path": fin_p,
        "target_path": fin_p,
        "path": fin_p,
        "txs": txs,
        "transactions": txs,
        "analytics": analytics,
        "user_reg_block": user_reg_block,
        "user_block": user_reg_block,
        "user_reg": user_reg_block,
        "existing_raw": existing_raw,
        "raw_text": existing_raw,
        "ref_date": today,
        "apply": True,
    }
    call_kwargs = {}
    missing_req = []
    for pname, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if pname in pool:
            call_kwargs[pname] = pool[pname]
        elif param.default is inspect.Parameter.empty:
            missing_req.append(pname)
    if missing_req:
        raise RuntimeError(f"Неизвестные обязательные параметры upsert_finance_dashboard{sig}: {missing_req}")

    upsert_finance_dashboard(**call_kwargs)
    if fin_p.exists():
        # OFFLINE_TOP_SYNC_V14: контрольная синхронизация верхних секций и дат
        from bricks.finance_engine import _sync_top_finance_sections
        after_raw = fin_p.read_text(encoding="utf-8-sig", errors="ignore")
        after_raw_synced = _sync_top_finance_sections(after_raw, txs, analytics)
        fixed_dates = ensure_clickable_dates_in_md(after_raw_synced)
        if fixed_dates != after_raw:
            atomic_write_text(fin_p, fixed_dates)
    return {"updated": True, "path": str(fin_p), "analytics": analytics}


# PENSION_INCOME_SYNC_V2: единый идемпотентный учет военной пенсии (70 000 руб./мес., Почта РФ) под точную схему tx_type='income_passive'
PROTECTED_PENSION_MONTHLY_RUB = 70000.0
PENSION_AUTO_START_YM = (2026, 12)
PENSION_TEXT_RE = re.compile(r"пенси\w*", flags=re.IGNORECASE)


def _tx_is_income(tx: dict) -> bool:
    tt = str(tx.get("tx_type") or "").strip().lower()
    if tt.startswith("income"):
        return True
    if tt.startswith(("expense", "invest", "transfer")) and tt:
        return False
    for k in ("direction", "type", "kind", "flow"):
        v = str(tx.get(k) or '').strip().lower()
        if v.startswith("income") or v in ("in", "доход", "+"):
            return True
        if v.startswith("expense") or v in ("out", "расход", "-"):
            return False
    if tx.get("is_income") is True:
        return True
    if tx.get("is_income") is False:
        return False
    return False


def _tx_is_passive_income(tx: dict) -> bool:
    if not _tx_is_income(tx):
        return False
    tt = str(tx.get("tx_type") or "").strip().lower()
    if tt == "income_passive" or "passive" in tt:
        return True
    if tt == "income_active":
        return False
    if tx.get("is_active") is False or tx.get("is_passive") is True:
        return True
    cat = str(tx.get("category") or "").lower()
    return any(w in cat for w in ("пассив", "пенс", "проч"))


def _tx_amount_rub(tx: dict) -> float:
    for k in ("amount_rub", "amount", "sum_rub", "rub", "value"):
        if k in tx and tx[k] is not None:
            try:
                return abs(float(tx[k]))
            except (TypeError, ValueError):
                pass
    return 0.0


def _tx_year_month(tx: dict) -> tuple[int, int]:
    if tx.get("year") and tx.get("month"):
        try:
            return int(tx["year"]), int(tx["month"])
        except (TypeError, ValueError):
            pass
    for k in ("date", "date_iso", "date_str", "day"):
        ds = str(tx.get(k) or "").strip()
        if not ds:
            continue
        m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", ds)
        if m_iso:
            return int(m_iso.group(1)), int(m_iso.group(2))
        m_ru = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", ds)
        if m_ru:
            return int(m_ru.group(3)), int(m_ru.group(2))
    return 0, 0


def _tx_text_blob(tx: dict) -> str:
    parts = [str(tx.get(k) or "") for k in ("description", "text", "raw", "note", "comment", "category", "subcategory", "source", "source_note")]
    return " ".join(parts)


def ensure_monthly_pension_in_txs(
    txs: list[dict],
    ref_date=None,
    monthly_rub: float = PROTECTED_PENSION_MONTHLY_RUB,
    start_ym: tuple[int, int] = PENSION_AUTO_START_YM,
) -> list[dict]:
    out = list(txs or [])
    ref = ref_date or date.today()
    ref_ym = (ref.year, ref.month)

    inc_template: dict = {}
    for t in out:
        if isinstance(t, dict) and _tx_is_passive_income(t):
            inc_template = dict(t)
            break
    if not inc_template:
        for t in out:
            if isinstance(t, dict) and _tx_is_income(t):
                inc_template = dict(t)
                break

    months_seen: set[tuple[int, int]] = {ref_ym}
    by_ym: dict[tuple[int, int], list[dict]] = {}
    for t in out:
        if not isinstance(t, dict):
            continue
        ym = _tx_year_month(t)
        if ym[0] > 0 and ym[1] > 0:
            by_ym.setdefault(ym, []).append(t)
            if ym >= start_ym and ym <= ref_ym:
                months_seen.add(ym)

    sample_date_val = str(inc_template.get("date") or "")
    date_is_ru = bool(re.match(r"^\d{2}\.\d{2}\.\d{4}", sample_date_val))

    added_yms: list[str] = []
    for y, m in sorted(months_seen):
        if (y, m) < start_ym or (y, m) > ref_ym:
            continue
        m_txs = by_ym.get((y, m), [])
        has_pension = False
        passive_sum = 0.0
        for t in m_txs:
            if not _tx_is_income(t):
                continue
            amt = _tx_amount_rub(t)
            blob = _tx_text_blob(t)
            if str(t.get("source") or "") == "auto_pension_post_rf":
                has_pension = True
                break
            if PENSION_TEXT_RE.search(blob) and amt >= 20000.0:
                has_pension = True
                break
            if _tx_is_passive_income(t):
                passive_sum += amt
        if has_pension or passive_sum >= 55000.0:
            continue

        d_iso = f'{y}-{m:02d}-05'
        d_ru = f'05.{m:02d}.{y}'
        syn = dict(inc_template) if inc_template else {}
        syn.update({
            "id": f"auto_pension_{y}_{m:02d}",
            "uid": f"auto_pension_{y}_{m:02d}",
            "tx_type": "income_passive",
            "date": d_ru if date_is_ru else d_iso,
            "date_iso": d_iso,
            "date_str": d_ru,
            "year": y,
            "month": m,
            "amount": float(monthly_rub),
            "amount_rub": float(monthly_rub),
            "category": "Пассивный доход и прочее",
            "description": f"Военная пенсия (наличные, Почта РФ, автоучет за {m:02d}.{y})",
            "text": f"Военная пенсия (наличные, Почта РФ, автоучет за {m:02d}.{y})",
            "note": f"Военная пенсия (наличные, Почта РФ, автоучет за {m:02d}.{y})",
            "source": "auto_pension_post_rf",
            "is_income": True,
            "is_active": False,
            "is_passive": True,
        })
        out.append(syn)
        added_yms.append(f"{m:02d}.{y}")

    if added_yms:
        log.info("[PENSION_SYNC] Автоучет военной пенсии (%.0f руб./мес.) применен к месяцам: %s", monthly_rub, ", ".join(added_yms))
    return out


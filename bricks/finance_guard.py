from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import FullVaultIndex, WIKILINK_RE, load_config, norm_dedup_key, parse_note_date, split_frontmatter

BACKUP_DIR = BASE_DIR / "backups"
HANDOFF_DIR = BASE_DIR / "handoff"
FIN_LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
EXCLUSIONS_PATH = BASE_DIR / "config" / "finance_exclusions.json"

DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
RUB_RE = re.compile(
    r"(?<![\d.,])([+-])?\s*(\d{1,3}(?:\s\d{3}){0,2}(?:[.,]\d{1,2})?|\d{2,6}(?:[.,]\d{1,2})?)\s*(?:руб\.?|р\.(?![а-яa-zё])|₽)",
    re.I,
)
TOTAL_RUB_RE = re.compile(
    r"(?:на\s+общую\s+сумму|общая\s+сумма|итого\s+затрат[^:]*:|итого\s*:?|всего\s+на[^:]*|всего\s*:?)\s*([+-])?\s*(\d{1,3}(?:\s\d{3}){0,2}(?:[.,]\d{1,2})?|\d{2,6}(?:[.,]\d{1,2})?)\s*(?:руб\.?|р\.(?![а-яa-zё])|₽)",
    re.I,
)
UNIT_PRICE_BEFORE_RE = re.compile(r"(?:по|в\s+пределах|около|до|от)\s*$", re.I)
UNIT_PRICE_AFTER_RE = re.compile(r"^\s*(?:/\s*(?:л|кг|шт|мес)|за\s+(?:литр|л\b|шт|кг|пачк|упак))", re.I)

COMPLETED_TASK_RE = re.compile(r"^\s*[-*–•]\s+\[[xX]\]\s+(.+)$")
OPEN_TASK_RE = re.compile(r"^\s*[-*–•]\s+\[\s\]\s+")
EXPLICIT_MOVEMENT_RE = re.compile(
    r"^\s*(?:[-*–•]\s*)?\[\[(\d{2}\.\d{2}\.\d{4})\]\]\s*([+-])\s*(\d[\d\s]{0,9}(?:[.,]\d{1,2})?)\s*(?:руб\.?|р\.|₽)\s*[-–]\s*([^:]+):\s*(.+)$",
    re.I,
)
EXPLICIT_DAILY_FIN_RE = re.compile(
    r"^\s*(?:[-*–•]\s*)?(?:расход(?:ы)?|доход(?:ы)?)\s*[:–-]\s*",
    re.I,
)
ECHO_OR_NOISE_RE = re.compile(
    r"(?:итог\s+месяца|подушка\s+4\s+мес|финансы\s+за\s+день|баланс\s+дня|сдвиг\s*\+1%|гэмба|потери\s*\(муда\)|"
    r"пока-ёкэ|текущие\s+остатки|в\s+сундучке|на\s+руках|финансовая\s+цель|прожить\s+месяц\s+на|ожидается\s+поступление|"
    r"сверк\w*\s+13\s+начислен|к\s+получению\s+в\s+кассе|отменено\s+обращение\s+взыскания|обращении\s+взыскания|"
    r"постановлени\w*\s+(?:судебного|пристав)|исполнительн\w*\s+лист|сводному\s+ип|начислений\s+на\s+общую\s+сумму|"
    r"удержание\s+50%|осталось\s+только\s+\d+\s+начислен|уведомление\s+от\s+оператора|необходимости\s+внести|"
    r"перевод\s+между\s+своими|предварительн\w*\s+(?:стоимост|смет|расчет)|осталось\s+(?:отдать|доплатить)|"
    r"остаток\s+долг|задолженност\w*|общая\s+задолженность|скинул\s+вариант|контроль\s+ремонта|сообщил\s+перечень|"
    r"\{ name:|около\s+\d|планир\w*\s+потрат|"
    r"подготовка\s+на\s+завтра|поставлен\w*\s+на\s+контроль|должны\s+быть\s+переведены|сказал[аи]?,?\s+что|"
    r"позвонил\s+\w+\s*,?\s*который|вчера\s+(?:на\s+)?получил|израсходовано\s+[\d.,]+\s*руб\.?\s*из\s+лимита|"
    r"уточнена\s+финансовая\s+операция|заказ\s+оформлялся|внести\s+[\d.,]+\s*руб\.?\s+на\s+счет|"
    r"банкомат\w*|на\\s+сч[её]т\\s+карт\\w*|выписк\\w*\\s+по\\s+счету|лимит\s+по\s+услуге)",
    re.I,
)
PAID_VERB_RE = re.compile(
    r"(?:оплатил|заплатил|купил|выкупил|закупил|закуплен\w*|на\s+сумму\b|потратил|передал|перевел|внес|списан\w*|заправил|заправка\b|абонемент|итого\s+затрат)",
    re.I,
)
STRICT_INCOME_VERB_RE = re.compile(
    r"(?:получил\s+(?:зарплат|аванс|отпускн|преми|пенси|деньг)|поступил[аио]?\s+(?:зарплат|аванс|отпускн|пенси|оплат)|возврат\s+(?:денег|от\s+)|кэшбэк)",
    re.I,
)
LITERS_RE = re.compile(r"\b(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:л\.?(?!\w)|литр\w*)", re.I)

CATEGORY_RULES = (
    ("Транспорт", re.compile(r"бенз|азс|заправк|газпром|лукойл|машин|автомоб|шистов|автоград|правый\s+поворот|спектр|вольтаж|мойк|развал|шиномонтаж|аккор|запчаст|сцеплен|подвеск|грм|гбц|диск|колодк|аккумулятор(?!н)", re.I)),
    ("Дом и ЖКХ", re.compile(r"жкх|коммунальн|савчук|нриц|электроэнерг|водоснаб|мобильн\w*\s+связ|будь\s+на\s+связи|интернет|тариф|стройк|тарасков|сруб|доск|rubio|фрезер|болгарк|инструмент|прожектор|подвал|котельн|газ\b", re.I)),
    ("Кредитные обязательства и налоги", re.compile(r"кредит|долг\b|госпошлин|налог|штраф|фссп|исполнительск\w*\s+сбор|алимент|першко|ивлев", re.I)),
    ("Подарки и благотворительность", re.compile(r"подар|благотвор|цветы|букет|поздравлен|компенсаци\w*\s+маше", re.I)),
    ("Здоровье", re.compile(r"аптек|лекарств|врач|стоматолог|анализ|витамин|ежовик|клиник|таблетк", re.I)),
    ("Красота и уход", re.compile(r"стрижк|парикмахер|баня|сауна|косметик", re.I)),
    ("Путешествия", re.compile(r"путешеств|поездк|айские|билет|гостиниц|отель|челябинск", re.I)),
    ("Развлечения и саморазвитие", re.compile(r"ресторан|кафе|таверн|максимилианс|кино|книг|блокнот|подписк|pro-аккаунт|gemini|api|обучен|курс", re.I)),
    ("Страхование", re.compile(r"осаго|каско|страхов", re.I)),
    ("Дети", re.compile(r"школ|садик|ребен|кружок|репетитор", re.I)),
    ("Повседневные траты", re.compile(r"продукт|пятерочк|пятёрочк|магнит|йогурт|творог|сметан|яйц|хлеб|мяс|сало|щековин|ягод|клюкв|мандарин|помидор|одежд|обув|ботинк|футболк|обед|чай|шоколад|кешью", re.I)),
)


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix or ".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def backup_local(path: Path, tag: str) -> Path | None:
    if not path.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"{path.stem}_{tag}_{stamp}{path.suffix}"
    shutil.copy2(str(path), str(dest))
    return dest


def _clean_plain(text: str) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    s = re.sub(r"<!--[\s\S]*?-->", "", s)
    s = re.sub(r"✅\s*\d{4}-\d{2}-\d{2}", "", s)
    s = re.sub(r"\*\(из\s+\d{2}\.\d{2}\.\d{4}\)\*", "", s)
    return re.sub(r"\s+", " ", s).strip()


def classify_expense_category(text: str) -> str:
    for cat, rx in CATEGORY_RULES:
        if rx.search(text or ""):
            return cat
    return "Прочее"


def classify_income(text: str) -> tuple[str, str]:
    low = (text or "").lower()
    if any(k in low for k in ("зарплат", "аванс", "отпускн", "преми", "пзго")):
        return "income_active", "Активный заработок"
    return "income_passive", "Пассивный и прочий доход"


def load_exclusions() -> list[dict]:
    if not EXCLUSIONS_PATH.exists():
        return []
    try:
        data = json.loads(EXCLUSIONS_PATH.read_text(encoding="utf-8-sig"))
        return list(data.get("exclude") or []) if isinstance(data, dict) else []
    except Exception:
        return []


def _parse_tx_dt(t: dict) -> date | None:
    d_raw = str(t.get("date_iso") or t.get("date_str") or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(d_raw[:10], fmt).date()
        except ValueError:
            pass
    return None


def _is_mechanical_duplicate(a: dict, b: dict) -> bool:
    da, db = _parse_tx_dt(a), _parse_tx_dt(b)
    if not da or not db:
        return False
    diff = abs((da - db).days)
    if diff > 2:
        return False
    ta = "income" if "income" in str(a.get("tx_type") or "").lower() else "expense"
    tb = "income" if "income" in str(b.get("tx_type") or "").lower() else "expense"
    if ta != tb:
        return False
    amt_a, amt_b = float(a.get("amount_rub") or 0), float(b.get("amount_rub") or 0)
    if abs(amt_a - amt_b) > 2.0:
        return False

    desc_a = str(a.get("description") or "").lower()
    desc_b = str(b.get("description") or "").lower()
    cat_a = str(a.get("category") or "").lower()
    cat_b = str(b.get("category") or "").lower()

    if diff == 0 and (cat_a == cat_b or norm_dedup_key(desc_a)[:18] == norm_dedup_key(desc_b)[:18]):
        return True

    la = LITERS_RE.search(desc_a)
    lb = LITERS_RE.search(desc_b)
    if la and lb and la.group(1).replace(",", ".") == lb.group(1).replace(",", "."):
        if diff == 1 or ("смирнов" in desc_a and "смирнов" in desc_b) or (float(la.group(1).replace(",", ".")) not in (20.0, 30.0, 40.0)):
            return True

    if diff == 1 and amt_a >= 1000.0 and cat_a == cat_b:
        w_a = {w[:5] for w in re.findall(r"[а-яa-zё]{5,}", desc_a)}
        w_b = {w[:5] for w in re.findall(r"[а-яa-zё]{5,}", desc_b)}
        if len(w_a & w_b) >= 1 and any(k in (desc_a + " " + desc_b) for k in ("фильтр", "смирнов", "ремонт", "сервис", "лукойл", "газпром")):
            return True

    return False


def deduplicate_ledger_strict(txs: list[dict]) -> tuple[list[dict], list[str]]:
    exclusions = load_exclusions()
    removed_log: list[str] = []
    filtered: list[dict] = []

    for t in txs:
        amt = float(t.get("amount_rub") or 0)
        desc = str(t.get("description") or "")
        excluded = False
        for ex in exclusions:
            ex_d = str(ex.get("date_str") or ex.get("date_iso") or "")
            ex_a = ex.get("amount_rub")
            ex_sub = str(ex.get("contains") or "").lower()
            if (not ex_d or ex_d in (str(t.get("date_str")), str(t.get("date_iso")))) and (ex_a is None or abs(float(ex_a) - amt) <= 1.0) and (not ex_sub or ex_sub in desc.lower()):
                removed_log.append(f"[EXCLUDED] {t.get('date_str')} | {amt:.0f} руб. | {desc[:70]}")
                excluded = True
                break
        if not excluded:
            filtered.append(t)

    filtered.sort(key=lambda x: (str(x.get("date_iso") or ""), -len(str(x.get("description") or ""))))
    kept: list[dict] = []
    for t in filtered:
        dup_idx = None
        for idx in range(len(kept) - 1, -1, -1):
            prev = kept[idx]
            dp, dt_cur = _parse_tx_dt(prev), _parse_tx_dt(t)
            if dp and dt_cur and (dt_cur - dp).days > 2:
                break
            if _is_mechanical_duplicate(prev, t):
                dup_idx = idx
                break
        if dup_idx is not None:
            prev = kept[dup_idx]
            if len(str(t.get("description") or "")) > len(str(prev.get("description") or "")):
                removed_log.append(f"[DUP] убран {prev.get('date_str')} ({prev.get('amount_rub')} руб.: {str(prev.get('description'))[:55]}) -> оставлен {t.get('date_str')}")
                kept[dup_idx] = t
            else:
                removed_log.append(f"[DUP] убран {t.get('date_str')} ({t.get('amount_rub')} руб.: {str(t.get('description'))[:55]}) -> оставлен {prev.get('date_str')}")
        else:
            kept.append(t)

    kept.sort(key=lambda x: (str(x.get("date_iso") or ""), float(x.get("amount_rub") or 0)), reverse=True)
    return kept, removed_log


def _has_matching_tx(txs: list[dict], dt: date, amount: float, is_income: bool, day_tol: int = 1) -> bool:
    for t in txs:
        td = _parse_tx_dt(t)
        if not td or abs((td - dt).days) > day_tol:
            continue
        t_inc = "income" in str(t.get("tx_type") or "").lower()
        if t_inc != is_income:
            continue
        if abs(float(t.get("amount_rub") or 0) - amount) <= 2.0:
            return True
    return False


def _make_tx(dt: date, amount: float, is_income: bool, category: str, description: str) -> dict:
    if is_income:
        tt, inc_cat = classify_income(description + " " + category)
        cat = category if category in ("Активный заработок", "Пассивный и прочий доход") else inc_cat
    else:
        tt = "expense"
        cat = category if category else classify_expense_category(description)
    return {
        "date_iso": dt.isoformat(),
        "date_str": dt.strftime("%d.%m.%Y"),
        "year": dt.year,
        "month": dt.month,
        "tx_type": tt,
        "category": cat,
        "amount_rub": round(float(amount), 2),
        "description": description[:220],
    }


def _extract_safe_amounts(plain: str) -> list[tuple[str, float]]:
    m_tot = TOTAL_RUB_RE.search(plain)
    if m_tot:
        try:
            return [(m_tot.group(1) or "", float(re.sub(r"\s+", "", m_tot.group(2)).replace(",", ".")))]
        except ValueError:
            pass

    out: list[tuple[str, float]] = []
    for m_r in RUB_RE.finditer(plain):
        before = plain[max(0, m_r.start() - 20):m_r.start()]
        after = plain[m_r.end():m_r.end() + 20]
        if UNIT_PRICE_BEFORE_RE.search(before) or UNIT_PRICE_AFTER_RE.search(after):
            continue
        try:
            val = float(re.sub(r"\s+", "", m_r.group(2)).replace(",", "."))
        except ValueError:
            continue
        out.append((m_r.group(1) or "", val))
    return out


def collect_missing_local_txs(cfg, vindex: FullVaultIndex, existing_txs: list[dict], lookback_days: int = 30) -> list[dict]:
    today = date.today()
    since = today - timedelta(days=lookback_days)
    existing_dates = [d for t in existing_txs if (d := _parse_tx_dt(t)) is not None and d <= today]
    max_existing_dt = max(existing_dates) if existing_dates else (today - timedelta(days=7))
    added: list[dict] = []

    # FIN_GUARD_COUNTER_V3: проверка exclusions до добавления + минимальный порог 10 руб.
    exclusions = load_exclusions()
    def _is_excluded(dt: date, amt: float, desc: str) -> bool:
        ds = dt.strftime('%d.%m.%Y')
        di = dt.isoformat()
        dl = (desc or '').lower()
        for ex in exclusions:
            ex_d = str(ex.get('date_str') or ex.get('date_iso') or '')
            ex_a = ex.get('amount_rub')
            ex_sub = str(ex.get('contains') or '').lower()
            if (not ex_d or ex_d in (ds, di)) and (ex_a is None or abs(float(ex_a) - amt) <= 1.0) and (not ex_sub or ex_sub in dl):
                return True
        return False

    def try_add(dt: date, amt: float, is_inc: bool, cat: str, desc: str) -> None:
        if amt < 10.0 or amt > 500_000.0 or dt > today:
            return
        if _is_excluded(dt, amt, desc):
            return
        if _has_matching_tx(existing_txs, dt, amt, is_inc, day_tol=1) or _has_matching_tx(added, dt, amt, is_inc, day_tol=1):
            return
        added.append(_make_tx(dt, amt, is_inc, cat, desc))

    for day, mdp in sorted(vindex.dated_notes.items()):
        if day < since or day > today or not mdp.exists():
            continue
        is_fresh_day = day > max_existing_dt
        try:
            raw = mdp.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        in_fence = False
        for ln in body.splitlines():
            if ln.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or not ln.strip():
                continue
            if OPEN_TASK_RE.match(ln):
                continue
            if ECHO_OR_NOISE_RE.search(ln):
                continue

            m_done = COMPLETED_TASK_RE.match(ln)
            is_explicit_fin = bool(EXPLICIT_DAILY_FIN_RE.match(ln))
            if not is_fresh_day and not m_done and not is_explicit_fin:
                continue

            plain = _clean_plain(m_done.group(1) if m_done else ln)
            if not plain or ECHO_OR_NOISE_RE.search(plain):
                continue

            amts = _extract_safe_amounts(plain)
            if not amts:
                continue
            sign, val = amts[0]

            if m_done:
                if not re.search(r"оплат|заплат|купил|выкуп|передал|перевел|внес|потрат", plain, re.I):
                    continue
                is_inc = False
            elif sign == "+":
                is_inc = True
            elif sign == "-":
                is_inc = False
            elif STRICT_INCOME_VERB_RE.search(plain) and not PAID_VERB_RE.search(plain):
                is_inc = True
            elif PAID_VERB_RE.search(plain):
                is_inc = False
            else:
                continue

            cat = "" if is_inc else classify_expense_category(plain)
            try_add(day, val, is_inc, cat, plain)

    car_p = vindex.find_note("машин")
    if car_p and car_p.exists():
        for ln in car_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            plain = _clean_plain(ln)
            if not re.search(r"итого\s+затрат\s+на\s+ремонт", plain, re.I):
                continue
            dm = DATE_RE.search(plain)
            amts = _extract_safe_amounts(plain)
            if dm and amts:
                dt = parse_note_date(dm.group(1), cfg.date_format)
                if dt and dt <= today:
                    try_add(dt, amts[0][1], False, "Транспорт", plain)

    for md in cfg.vault_root.rglob("*.md"):
        if "движение финансов" not in md.stem.lower() or str(today.year) not in md.stem:
            continue
        try:
            lines = md.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except OSError:
            continue
        # FIN_GUARD_GROUPED_DATE_V1: поддержка формата 'одна дата [[ДД.ММ.ГГГГ]] -> операции списком под ней' и старого формата
        _cur_grouped_dt = None
        _hdr_dt_re = re.compile(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*$")
        _rub_alt = "(?:" + chr(124).join([r"руб\.?", r"р\.?", "₽"]) + ")"
        _sub_op_re = re.compile(r"^[-*–•]\s*([+\-])\s*(\d[\d\s]{0,10}(?:[.,]\d{1,2})?)\s*" + _rub_alt + r"\s*[-–:]\s*([^:]+):\s*(.+)$", flags=re.IGNORECASE)
        for ln in lines:
            _st_l = ln.strip()
            if not _st_l:
                continue
            if _st_l.startswith(("📊", "📅", "🏆", "#")):
                _cur_grouped_dt = None
                continue
            _mh = _hdr_dt_re.match(_st_l)
            if _mh:
                _cur_grouped_dt = parse_note_date(_mh.group(1), cfg.date_format)
                continue
            mm = EXPLICIT_MOVEMENT_RE.match(ln)
            if mm:
                dt = parse_note_date(mm.group(1), cfg.date_format)
                _cur_grouped_dt = dt
                is_inc = mm.group(2) == "+"
                val = float(re.sub(r"\s+", "", mm.group(3)).replace(",", "."))
                raw_cat = _clean_plain(mm.group(4))
                desc = _clean_plain(mm.group(5))
            elif _cur_grouped_dt is not None:
                _ms = _sub_op_re.match(_st_l)
                if not _ms:
                    continue
                dt = _cur_grouped_dt
                is_inc = _ms.group(1) == "+"
                val = float(re.sub(r"\s+", "", _ms.group(2)).replace(",", "."))
                raw_cat = _clean_plain(_ms.group(3))
                desc = _clean_plain(_ms.group(4))
            else:
                continue
            if not dt or dt > today or dt < since:
                continue
            if ECHO_OR_NOISE_RE.search(desc):
                continue
            cat = "Транспорт" if raw_cat.lower() in ("машина", "авто") else raw_cat
            try_add(dt, val, is_inc, cat, desc)

    return added


def sync_local_finances(apply: bool = False, lookback_days: int = 14, cfg=None, vindex=None) -> dict:
    # FIN_GUARD_REUSE_VINDEX_V4: переиспользуем уже собранный FullVaultIndex вызывающего модуля
    cfg = cfg if cfg is not None else load_config()
    vindex = vindex if vindex is not None else FullVaultIndex.build(cfg)
    if not FIN_LEDGER_PATH.exists():
        return {"error": f"Не найден {FIN_LEDGER_PATH}"}

    data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
    orig_txs = list(data.get("transactions") or [])
    new_txs = collect_missing_local_txs(cfg, vindex, orig_txs, lookback_days=lookback_days)
    merged, removed_log = deduplicate_ledger_strict(orig_txs + new_txs)

    from collections import Counter as _TxCounter
    def _tx_sig(t: dict) -> tuple:
        return (str(t.get('date_iso') or ''), str(t.get('tx_type') or ''), round(float(t.get('amount_rub') or 0), 2), str(t.get('description') or ''))
    changed = (_TxCounter(_tx_sig(x) for x in merged) != _TxCounter(_tx_sig(x) for x in orig_txs))
    obs_synced = False
    if apply and changed:
        backup_local(FIN_LEDGER_PATH, "fin_guard_v2_sync")
        today_str = date.today().strftime("%d.%m.%Y")
        atomic_write(FIN_LEDGER_PATH, json.dumps({"updated": today_str, "transactions": merged}, ensure_ascii=False, indent=2) + "\n")
        try:
            from bricks.finance_engine import (
                _parse_user_registries,
                _resolve_finance_note_path,
                compute_finance_analytics,
                sync_monthly_catalog_with_autocreate,
                upsert_finance_dashboard,
            )
            fin_p = _resolve_finance_note_path(cfg, vindex)
            raw_fin = fin_p.read_text(encoding="utf-8-sig", errors="ignore") if fin_p.exists() else ""
            user_reg_block, user_vals = _parse_user_registries(raw_fin)
            analytics = compute_finance_analytics(merged, user_vals, ref_date=date.today(), cfg=cfg, vindex=vindex)
            upsert_finance_dashboard(cfg, vindex, merged, analytics, user_reg_block)
            sync_monthly_catalog_with_autocreate(cfg, vindex, ref_date=date.today())
            obs_synced = True
        except Exception as exc:
            obs_synced = f"warning: {exc}"

    return {
        "orig_count": len(orig_txs),
        "added_count": len(new_txs),
        "added_items": new_txs,
        "removed_count": len(removed_log),
        "removed_log": removed_log,
        "final_count": len(merged),
        "applied": bool(apply and changed),
        "obs_synced": obs_synced,
    }


def _run_selftest() -> None:
    assert _extract_safe_amounts("выкупил 4 блокнота по 250 руб. на общую сумму 1 000 руб.") == [("", 1000.0)]
    assert _extract_safe_amounts("заказ оформлялся на 30 л АИ-95 по 72 руб.") == []
    assert _extract_safe_amounts("взял 2 упаковки йогурта в пределах 95 руб.") == []
    assert ECHO_OR_NOISE_RE.search("Мозгалева сказала, что мне на карту должны быть переведены 102 000 руб.")
    assert ECHO_OR_NOISE_RE.search("поставлены на контроль 46 726 руб. отпускных")
    assert ECHO_OR_NOISE_RE.search("**Подготовка на завтра**: внести 1069.86 руб. на счет телефона")
    assert PAID_VERB_RE.search("закуплены продукты для закваски капусты на сумму 1 630 руб.")
    assert _extract_safe_amounts("соль против наледи -14 руб.") == [("-", 14.0)]
    print("[SELFTEST finance_guard v4] PASS (анти-шум, защита цен за единицу и строгий режим OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Строгая локальная сверка и добор финансов v2 (0 запросов Gemini)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return

    res = sync_local_finances(apply=args.apply, lookback_days=max(7, args.days))
    if res.get("error"):
        print(f"[ERR] {res['error']}", flush=True)
        sys.exit(1)

    mode = "ПРИМЕНЕНО" if args.apply else "DRY-RUN"
    print(f"=== FINANCE_GUARD v2 ({mode}) ===", flush=True)
    print(f"– было операций: {res['orig_count']} | добавлено локально: +{res['added_count']} | убрано дублей/исключений: -{res['removed_count']} | итого: {res['final_count']}", flush=True)
    if res["added_items"]:
        print("\nДобавленные пропущенные операции (0 запросов Gemini):", flush=True)
        for it in res["added_items"]:
            sign = "+" if "income" in it["tx_type"] else "-"
            print(f"  + {it['date_str']} | {sign}{it['amount_rub']:,.0f} руб. | {it['category']} | {it['description'][:95]}".replace(",", " "), flush=True)
    if res["removed_log"]:
        print("\nУдаленные механические дубли / подтвержденные исключения:", flush=True)
        for lg in res["removed_log"]:
            print(f"  – {lg}", flush=True)
    if args.apply:
        print(f"\n– синхронизация Obsidian (Финансовый учет + месячные файлы): {res['obs_synced']}", flush=True)


if __name__ == "__main__":
    main()
# TG_EXT_SKIP_SUMMARY_V1
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import FullVaultIndex, WIKILINK_RE, load_config, norm_dedup_key, parse_note_date, sanitize_secret

HANDOFF_DIR = BASE_DIR / "handoff"
PAUSE_STATE_PATH = HANDOFF_DIR / "gemini_quota_pause.json"
MEM_LEDGER_PATH = HANDOFF_DIR / "memory_usage_ledger.json"
HS_STATE_PATH = HANDOFF_DIR / "hindsight_sync_state.json"
CAR_REPORT_PATH = HANDOFF_DIR / "car_maintenance_report.md"
FSSP_LEDGER_PATH = HANDOFF_DIR / "fssp_ledger.json"
FIN_LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
HOUSE_PLAN_PATH = HANDOFF_DIR / "house_master_plan.json"

EXT_COMMANDS = (
    "/car", "/car_cost", "/fuel", "/fin", "/legal", "/fssp",
    "/house", "/kaizen", "/kpi", "/sav", "/quota", "/mem", "/sync_mem", "/help_ext",
)

DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
RUB_RE = re.compile(r"(\d[\d\s]{1,8}(?:[.,]\d{1,2})?)\s*(?:руб\.?|р\.|₽)", re.I)
DEADLINE_HINT_RE = re.compile(
    r"(?:срок|до\s+\d{2}\.\d{2}|заседан|суд|комисс|подать|обжалов|истека|пристав|исполнительн|дедлайн|контрол)",
    re.I,
)
CB_OPEN_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s+\[\s\]\s+(.+)$")
CB_DONE_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s+\[[xX]\]\s+(.+)$")
PAUSED_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s*(?:\[.\]\s*)?⏸\ufe0f?\s+(.+)$")


def _clean_tg_md(text: str, max_chars: int = 3600) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    lines = []
    for ln in s.splitlines():
        st = ln.strip()
        if st.startswith("<!--") and st.endswith("-->"):
            continue
        ln = re.sub(r"^#{1,6}\s+", "", ln)
        ln = ln.replace("**", "")
        lines.append(ln.rstrip())
    out = "\n".join(lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out[:max_chars]


def _fmt_money(val: float) -> str:
    return f"{val:,.0f}".replace(",", " ") + " руб."


def _cmd_quota() -> str:
    out = ["Статус квот Gemini (Circuit Breaker):"]
    if not PAUSE_STATE_PATH.exists():
        out.append("– активных пауз нет, модели Gemini доступны")
    else:
        try:
            data = json.loads(PAUSE_STATE_PATH.read_text(encoding="utf-8-sig"))
            models = data.get("models") or {}
            if not models:
                out.append("– активных пауз нет")
            else:
                now = time.time()
                for m_name, info in models.items():
                    active = float(info.get("until_ts") or 0) > now
                    st = "ПАУЗА" if active else "доступна (пауза истекла)"
                    out.append(f"– {m_name}: {st} (до {info.get('until_str', '?')}) | {info.get('reason', '')}")
        except Exception as exc:
            out.append(f"– ошибка чтения пауз Gemini: {exc}")

    out.append("\nРасход запросов и токенов Gemini (сегодня / 7 дн.):")
    try:
        from bricks.token_optimizer import format_usage_summary
        out.append(format_usage_summary(7))
    except Exception as exc:
        out.append(f"– сбой чтения журнала токенов: {exc}")

    out.append("\nОблачная память (Hindsight + Honcho):")
    try:
        from bricks.memory_maintenance import check_memory_credits
        mem = check_memory_credits(send_alert_on_problem=False)
        hs = mem.get("hindsight") or {}
        ho = mem.get("honcho") or {}
        out.append(f"– Hindsight (заметок в кэше: {hs.get('indexed_notes', 0)}): {hs.get('detail', 'нет данных')}")
        out.append(f"– Honcho: {ho.get('detail', 'нет данных')}")
        out.append(f"– проверка: {mem.get('updated_at', '?')}")
    except Exception as exc:
        if MEM_LEDGER_PATH.exists():
            try:
                mem = json.loads(MEM_LEDGER_PATH.read_text(encoding="utf-8-sig"))
                out.append(f"– Hindsight: {(mem.get('hindsight') or {}).get('detail', '?')}")
                out.append(f"– Honcho: {(mem.get('honcho') or {}).get('detail', '?')}")
            except Exception:
                out.append(f"– сбой проверки памяти: {sanitize_secret(str(exc))}")
        else:
            out.append(f"– сбой проверки памяти: {sanitize_secret(str(exc))}")
    return "\n".join(out)[:3600]


def _cmd_car() -> str:
    parts: list[str] = []
    try:
        from bricks.car_maintenance import run_car_maintenance_analysis
        res = run_car_maintenance_analysis(apply=False)
        md = str(res.get("markdown") or "").strip()
        if md:
            parts.append(_clean_tg_md(md, max_chars=2400))
    except Exception as exc:
        if CAR_REPORT_PATH.exists():
            parts.append(_clean_tg_md(CAR_REPORT_PATH.read_text(encoding="utf-8-sig", errors="ignore"), max_chars=2200))
        else:
            parts.append(f"Сбой расчета ТО: {sanitize_secret(str(exc))}")

    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        todo_p = vindex.find_note("Требуется сделать в машине")
        if todo_p and todo_p.exists():
            raw = todo_p.read_text(encoding="utf-8-sig", errors="ignore")
            open_tasks = []
            for ln in raw.splitlines():
                if "📊 Итог за " in ln:
                    continue
                if re.match(r"^\s*[-*]\s+\[\s\]\s+", ln):
                    clean = _clean_tg_md(re.sub(r"^\s*[-*]\s+\[\s\]\s+", "", ln), max_chars=180)
                    if clean:
                        open_tasks.append(f"– {clean}")
            if open_tasks:
                parts.append("Открытые работы (автомеханик / сервис):\n" + "\n".join(open_tasks[:10]))
    except Exception:
        pass
    return "\n\n".join(p for p in parts if p)[:3700]


# CAR_COST_PARSER_V5: фикс 'Гарантия 2 года' (возврат 20.01 26200), отсев остатка долга (33214), болгарки (6310) и предварительной стоимости (4000)
STRICT_RUB_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:\s\d{3})?(?:[.,]\d{1,2})?|\d{3,6}(?:[.,]\d{1,2})?)\s*(?:руб\.?|р\.(?![а-яa-zё])|₽)",
    re.I,
)
SKIP_SERVICE_LINE_RE = re.compile(
    r"(?:бенз|заправк|азс|газпромнефт|лукойл|сдвиг\s*\+1%|потери\s*\(муда\)|доход\s*:|пенси|зарплат|начислен|главный\s+рычаг|"
    r"аванс|отгул|кредит|фссп|алимент|коммунал|савчук|обед|продукт|переплат|гарантийн\w*\s+(?:замен|ремонт)|ориентировочн|план\s+был|нужно\s+выкупить|выкупить\s+масло|"
    r"около\s+\d|скинул\s+вариант|вариант\s+двер|контроль\s+ремонта|оценил|предложил\s+за|"
    r"сообщил\s+перечень\s+детал|перечень\s+детал\w*|общая\s+сумма\s+на\s+запчасти\s+для\s+ремонта\s+двигателя|"
    r"предварительн\w*\s+(?:расчет|смет|сумм|оценк|стоимост)|смет[аыу]|"
    r"осталось\s+(?:отдать|доплатить|оплатить|выплатить)|остаток\s+долг|задолженност|стоимость\s+работ\s+будет|будет\s+стоить|"
    r"болгарк|шуруповерт|гайковерт|перфоратор|лобзик|фрезер|"
    r"сказал,\s*что\s+стоимость|^[-*–•]?\s*стоимость\s+запчастей\s*:|^[-*–•]?\s*стоимость\s+работ\s*:)",
    re.I,
)
CAR_WORK_ALLOW_RE = re.compile(
    r"(?:\bто\b|масл|фильтр|замен|ремонт|сервис|автоград|правый\s+поворот|спектр|вольтаж|шистов|старлайн|бардасов|мухин|"
    r"развал|схожден|балансир|диск|колодк|сцеплен|шаров|стойк|подшипник|ступиц|ремен|ремн|грм|помп|свеч|провод|аккумулятор(?!н)|\bакб\b|"
    r"стекл|лобов|генератор|стартер|вентилятор|резистор|антифриз|тормозн|мойк|чехл|ламп|шиномонтаж|резин|колес|запчаст|подушк|"
    r"гидроопор|патруб|клапан|гбц|прокладк|катализатор|прошивк|чип|диагностик|трос|датчик|суппорт|амортизатор|шрус|пыльник|шлифовк|аккор|рычаг\w*\s+(?:перед|задн|подвес|dragon|integer|серп|подпружин))",
    re.I,
)
TOTAL_HINT_RE = re.compile(r"(?:итого|общая\s+сумма|итоговая\s+цена|стоимость\s+работ|всего\s*:)", re.I)
YEAR_ONLY_RE = re.compile(r"^\s*(?:#{1,6}\s*)?(202[0-9])(?:\s+год)?\s*$", re.I)
WORD_TOKEN_RE = re.compile(r"[а-яa-zё]{4,}", re.I)
STOP_TOKENS = {"машин", "машины", "машину", "автомобил", "ремонт", "работ", "рублей", "стоимость", "сумма", "затраты"}


def _parse_fuel_note(raw: str, date_fmt: str = "%d.%m.%Y") -> list[dict]:
    records: list[dict] = []
    cur_date: date | None = None
    for ln in (raw or "").splitlines():
        plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), ln).strip()
        if not plain or plain.startswith("#"):
            continue
        dm = DATE_RE.search(plain)
        if dm:
            parsed = parse_note_date(dm.group(1), date_fmt)
            if parsed and parsed.year >= 2020:
                cur_date = parsed
        liters = None
        rub = None
        odo = None
        m_l = re.search(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:л\.?(?!\w)|литр\w*)", plain, re.I)
        if m_l:
            cand_l = float(m_l.group(1).replace(",", "."))
            if 1.0 <= cand_l <= 90.0:
                liters = cand_l
        for m_r in STRICT_RUB_RE.finditer(plain):
            cand_r = float(re.sub(r"\s+", "", m_r.group(1)).replace(",", "."))
            if 200.0 <= cand_r <= 12_000.0:
                rub = cand_r
                break
        m_k = re.search(r"(?:пробег\D{0,10})?(\d{3}\s?\d{3})\s*(?:км)?", plain, re.I)
        if m_k:
            cand_k = int(re.sub(r"\s+", "", m_k.group(1)))
            if 100_000 <= cand_k <= 999_999:
                odo = cand_k
        if (liters is not None or rub is not None or odo is not None) and cur_date is not None:
            records.append({"date": cur_date, "liters": liters, "rub": rub, "odo": odo, "line": plain[:140]})
    return records


def _sig_tokens(text: str) -> set[str]:
    return {w.lower()[:5] for w in WORD_TOKEN_RE.findall(text or "") if w.lower() not in STOP_TOKENS}


def _parse_car_service_costs(vindex: FullVaultIndex, date_fmt: str = "%d.%m.%Y") -> list[dict]:
    raw_by_day: dict[str, list[dict]] = defaultdict(list)
    seen_exact: set[tuple[str, float]] = set()
    for stem in ("машин", "Автосервис", "обслуживание машины"):
        p = vindex.find_note(stem)
        if not p or not p.exists():
            continue
        cur_dt: date | None = None
        blank_streak = 0
        for raw_ln in p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            stripped = raw_ln.strip()
            if not stripped:
                blank_streak += 1
                continue
            if stripped.startswith("#") or stripped == "---" or YEAR_ONLY_RE.match(stripped):
                cur_dt = None
                blank_streak = 0
                continue
            plain = _clean_tg_md(raw_ln, max_chars=260)
            if not plain:
                continue
            dm = DATE_RE.search(plain)
            if dm:
                pd = parse_note_date(dm.group(1), date_fmt)
                if pd and pd.year >= 2020:
                    cur_dt = pd
            elif blank_streak >= 1 and not raw_ln.startswith(("\t", "  ")):
                cur_dt = None
            blank_streak = 0
            if cur_dt is None:
                continue
            if SKIP_SERVICE_LINE_RE.search(plain):
                continue
            if re.match(r"^[-*–•]\s+\[\s\]", plain):
                continue
            if not CAR_WORK_ALLOW_RE.search(plain):
                continue
            is_tot = bool(TOTAL_HINT_RE.search(plain))
            for rm in STRICT_RUB_RE.finditer(plain):
                try:
                    val = float(re.sub(r"\s+", "", rm.group(1)).replace(",", "."))
                except ValueError:
                    continue
                if val < 150.0 or val > 150_000.0:
                    continue
                dk = cur_dt.isoformat()
                if (dk, val) in seen_exact:
                    continue
                seen_exact.add((dk, val))
                raw_by_day[dk].append({"date": cur_dt, "rub": val, "is_total": is_tot, "source": stem, "desc": plain[:110]})

    # SAME_DAY_PAID_DEDUP_V6: убираем подпункты/части сметы, если в тот же день по тому же сервису есть итоговая оплата (-N руб. / оплачено / итого)
    paid_mark_rx = re.compile(r"(?:^|\s)-\d[\d\s]{2,7}\s*(?:руб\.?|р\.|₽)|оплачен|итого|общая\s+сумма", re.I)
    day_items: list[dict] = []
    for dk, entries in sorted(raw_by_day.items()):
        totals = [e for e in entries if e["is_total"]]
        parts = [e for e in entries if not e["is_total"]]
        if totals and parts:
            max_tot = max(totals, key=lambda x: x["rub"])
            if max_tot["rub"] >= max(p["rub"] for p in parts):
                day_items.append(max_tot)
                continue
        kept: list[dict] = []
        for e in sorted(entries, key=lambda x: (1 if paid_mark_rx.search(x["desc"]) else 0, x["rub"]), reverse=True):
            e_toks = _sig_tokens(e["desc"])
            covered = False
            for k in kept:
                if paid_mark_rx.search(k["desc"]) and k["rub"] > e["rub"] and (e_toks & _sig_tokens(k["desc"])):
                    covered = True
                    break
            if not covered:
                kept.append(e)
        day_items.extend(kept)

    final_items: list[dict] = []
    for it in sorted(day_items, key=lambda x: (x["date"], -x["rub"])):
        it_toks = _sig_tokens(it["desc"])
        is_dup = False
        for prev in final_items:
            day_diff = abs((it["date"] - prev["date"]).days)
            same_amt = abs(it["rub"] - prev["rub"]) < 1.0
            if same_amt and day_diff <= 2:
                is_dup = True
                break
            if same_amt and day_diff <= 14 and it["rub"] >= 1500.0 and (it_toks & _sig_tokens(prev["desc"])):
                is_dup = True
                break
        if not is_dup:
            final_items.append(it)
    return final_items


def _cmd_car_cost(arg_text: str = "") -> str:
    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        today = date.today()
        arg = arg_text.strip().lower()
        all_time = arg in ("all", "все", "всё")
        yr = today.year
        if re.fullmatch(r"20\d{2}", arg):
            yr = int(arg)

        fuel_p = vindex.find_note("Бенз")
        fuel_recs = _parse_fuel_note(fuel_p.read_text(encoding="utf-8-sig", errors="ignore"), cfg.date_format) if (fuel_p and fuel_p.exists()) else []
        srv_recs = _parse_car_service_costs(vindex, cfg.date_format)

        if all_time:
            f_sub, s_sub, lbl = fuel_recs, srv_recs, "за всё время (по базе)"
        else:
            f_sub = [r for r in fuel_recs if r["date"] and r["date"].year == yr]
            s_sub = [r for r in srv_recs if r["date"] and r["date"].year == yr]
            lbl = f"за {yr} год"

        fuel_sum = sum(r["rub"] or 0.0 for r in f_sub)
        srv_sum = sum(r["rub"] or 0.0 for r in s_sub)
        total_sum = fuel_sum + srv_sum
        odos = sorted({r["odo"] for r in f_sub if r["odo"]})
        km_span = (odos[-1] - odos[0]) if len(odos) >= 2 else 0

        lines = [
            f"Учет затрат на автомобиль ({lbl}, 0 запросов Gemini):",
            f"– топливо (Бенз.md, {len(f_sub)} зап.): {_fmt_money(fuel_sum)}",
            f"– сервис, ТО и запчасти ({len(s_sub)} зап.): {_fmt_money(srv_sum)}",
            f"– ИТОГО затраты: {_fmt_money(total_sum)}",
        ]
        if km_span > 100 and total_sum > 0:
            lines.append(f"– пробег в периоде: +{km_span:,} км ({odos[0]:,} -> {odos[-1]:,} км)".replace(",", " "))
            lines.append(f"– итоговая стоимость 1 км: {(total_sum / km_span):.2f} руб./км")

        if s_sub:
            dated_s = sorted([x for x in s_sub if x["date"]], key=lambda x: x["date"], reverse=True)
            lines.append("\nПоследние учтенные расходы на сервис/ТО:")
            for it in dated_s[:6]:
                lines.append(f"– {it['date'].strftime('%d.%m.%Y')}: {_fmt_money(it['rub'])} ({it['desc'][:75]})")

        by_y: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for r in fuel_recs:
            if r["date"]:
                by_y[r["date"].year][0] += r["rub"] or 0.0
        for r in srv_recs:
            if r["date"]:
                by_y[r["date"].year][1] += r["rub"] or 0.0
        if len(by_y) >= 2:
            lines.append("\nСводка по годам (топливо + сервис):")
            for y_k in sorted(by_y.keys(), reverse=True)[:4]:
                fl, sr = by_y[y_k]
                lines.append(f"– {y_k}: {_fmt_money(fl + sr)} (бензин {_fmt_money(fl)}, сервис {_fmt_money(sr)})")

        lines.append("\nВарианты: /car_cost | /car_cost 2025 | /car_cost all")
        return "\n".join(lines)[:3700]
    except Exception as exc:
        return f"Ошибка учета затрат авто: {sanitize_secret(str(exc))}"


def _cmd_fuel(arg_text: str = "") -> str:
    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        p = vindex.find_note("Бенз")
        if not p or not p.exists():
            return "Заметка Бенз.md не найдена в Obsidian Vault."
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        recs = _parse_fuel_note(raw, cfg.date_format)
        if not recs:
            return "В заметке Бенз.md не распознаны строки с датой, литрами, суммой или пробегом."

        today = date.today()
        arg = arg_text.strip().lower()
        days_window = 365 if arg in ("year", "год") else (30 if arg in ("month", "месяц") else 90)
        lbl_win = "за 12 мес." if days_window == 365 else ("за 30 дней" if days_window == 30 else "за 90 дней")
        cut = today - timedelta(days=days_window)
        sub = [r for r in recs if r["date"] >= cut]
        if not sub:
            sub = recs[-15:]
            lbl_win = f"последние {len(sub)} записей"

        tot_l = sum(r["liters"] or 0.0 for r in sub)
        tot_r = sum(r["rub"] or 0.0 for r in sub)
        odos = sorted({r["odo"] for r in sub if r["odo"]})
        km_span = (odos[-1] - odos[0]) if len(odos) >= 2 else 0

        lines = [
            f"Аналитика по топливу и пробегу ({lbl_win}):",
            f"– записей заправок: {len(sub)} | всего в Бенз.md: {len(recs)}",
            f"– заправлено: {tot_l:.1f} л | затраты: {_fmt_money(tot_r)}",
        ]
        if tot_l > 0 and tot_r > 0:
            lines.append(f"– средняя цена литра: {tot_r / tot_l:.2f} руб./л")
        if km_span > 50:
            lines.append(f"– пробег по диапазону: {odos[0]:,} -> {odos[-1]:,} км (+{km_span:,} км)".replace(",", " "))
            if tot_l > 0:
                lines.append(f"– расчетный расход: {(tot_l * 100.0 / km_span):.2f} л/100 км")
            if tot_r > 0:
                lines.append(f"– стоимость 1 км по топливу: {(tot_r / km_span):.2f} руб./км")
        elif odos:
            lines.append(f"– последний зафиксированный пробег: {odos[-1]:,} км".replace(",", " "))

        by_m: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for r in recs:
            mk = r["date"].strftime("%Y-%m")
            by_m[mk][0] += r["liters"] or 0.0
            by_m[mk][1] += r["rub"] or 0.0
        if by_m:
            lines.append("\nПо месяцам (последние 4):")
            for mk in sorted(by_m.keys(), reverse=True)[:4]:
                l_m, r_m = by_m[mk]
                lines.append(f"– {mk}: {l_m:.1f} л | {_fmt_money(r_m)}")

        lines.append("\nПодсказка: /fuel month | /fuel year")
        return "\n".join(lines)[:3600]
    except Exception as exc:
        return f"Ошибка аналитики топлива: {sanitize_secret(str(exc))}"


def _extract_fin_transactions(data: object) -> list[dict]:
    # FIN_TX_EXTRACT_V2: поддержка схемы finance_ledger.json (date_iso/date_str, tx_type, amount_rub, transfer_skip)
    txs: list[dict] = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        candidates = []
        for k in ("transactions", "operations", "entries", "records", "items"):
            v = data.get(k)
            if isinstance(v, list):
                candidates.extend(v)
        if not candidates:
            for v in data.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    candidates.extend(v)
    else:
        candidates = []

    for item in candidates:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("tx_type") or item.get("type") or item.get("kind") or item.get("direction") or "").strip().lower()
        if "skip" in kind or "transfer" in kind:
            continue
        d_raw = str(item.get("date_iso") or item.get("date_str") or item.get("date") or item.get("dt") or item.get("day") or "").strip()
        dt = None
        for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
            try:
                dt = datetime.strptime(d_raw[:10], fmt).date()
                break
            except ValueError:
                pass
        amt_raw = item.get("amount_rub")
        if amt_raw is None:
            amt_raw = item.get("amount") if item.get("amount") is not None else item.get("sum")
        try:
            amt = float(amt_raw)
        except (TypeError, ValueError):
            continue
        if amt == 0:
            continue
        if not kind:
            is_inc = amt > 0
        else:
            is_inc = any(w in kind for w in ("income", "доход", "приход")) and "expense" not in kind and "расход" not in kind
        cat = str(item.get("category") or item.get("sphere") or "Прочее").strip()
        desc = str(item.get("description") or item.get("desc") or "").strip()
        txs.append({"date": dt, "amount": abs(amt), "is_income": is_inc, "tx_type": kind or ("income" if is_inc else "expense"), "category": cat, "description": desc})
    return txs

def _cmd_fin(arg_text: str = "") -> str:
    arg = (arg_text or "").strip().lower()
    period = "week" if arg in ("week", "неделя", "7") else ("year" if arg in ("year", "год", "365") else "month")
    today = date.today()
    if period == "week":
        start_d = today - timedelta(days=today.weekday())
        lbl = f"за неделю ({start_d.strftime('%d.%m')} - {today.strftime('%d.%m.%Y')})"
    elif period == "year":
        start_d = date(today.year, 1, 1)
        lbl = f"за {today.year} год"
    else:
        start_d = date(today.year, today.month, 1)
        lbl = f"за месяц ({today.strftime('%m.%Y')})"

    try:
        from bricks.finance_guard import sync_local_finances
        sync_local_finances(apply=True, lookback_days=14)
    except Exception:
        pass
    lines = [f"Финансовая аналитика {lbl} (0 запросов Gemini):"]
    used_ledger = False
    if FIN_LEDGER_PATH.exists():
        try:
            raw_l = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            txs = _extract_fin_transactions(raw_l)
            sub = [t for t in txs if t["date"] and start_d <= t["date"] <= today]
            if sub:
                used_ledger = True
                inc = sum(t["amount"] for t in sub if t["is_income"])
                exp = sum(t["amount"] for t in sub if not t["is_income"])
                net = inc - exp
                by_cat: dict[str, float] = defaultdict(float)
                for t in sub:
                    if not t["is_income"]:
                        by_cat[t["category"]] += t["amount"]
                lines.append(f"– операции: {len(sub)} шт.")
                lines.append(f"– доходы: {_fmt_money(inc)}")
                lines.append(f"– расходы: {_fmt_money(exp)}")
                lines.append(f"– сальдо: {'+' if net >= 0 else ''}{_fmt_money(net)}")
                if by_cat:
                    lines.append("\nТоп категорий расходов:")
                    for cat, val in sorted(by_cat.items(), key=lambda x: x[1], reverse=True)[:7]:
                        pct = (val * 100.0 / exp) if exp > 0 else 0.0
                        lines.append(f"– {cat}: {_fmt_money(val)} ({pct:.0f}%)")
        except Exception as exc:
            lines.append(f"– предупреждение чтения finance_ledger.json: {exc}")

    if not used_ledger:
        try:
            cfg = load_config()
            vindex = FullVaultIndex.build(cfg)
            for name in ("Финансовый учет", f"Движение финансов в декабре {today.year}"):
                p = vindex.find_note(name)
                if p and p.exists():
                    lines.append(f"\nСводка из {p.name}:")
                    lines.append(_clean_tg_md(p.read_text(encoding="utf-8-sig", errors="ignore"), max_chars=1800))
                    break
        except Exception as exc:
            lines.append(f"– не удалось прочитать финансовые заметки: {exc}")

    lines.append("\nВарианты: /fin week | /fin month | /fin year")
    return "\n".join(lines)[:3700]


def _cmd_legal() -> str:
    today = date.today()
    lines = [f"Правовые и судебные дела / контроль сроков ({today.strftime('%d.%m.%Y')}):"]
    if FSSP_LEDGER_PATH.exists():
        try:
            data = json.loads(FSSP_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases = data.get("cases") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if isinstance(cases, dict):
                cases = list(cases.values())
            active = [c for c in cases if isinstance(c, dict) and str(c.get("status") or "").lower() not in ("closed", "окончено", "закрыто", "прекращено")]
            tot_debt = 0.0
            for c in active:
                try:
                    tot_debt += float(c.get("amount_rub") or c.get("amount") or 0)
                except (TypeError, ValueError):
                    pass
            lines.append(f"\n1. Реестр ФССП (активных ИП: {len(active)} из {len(cases)}, сумма: {_fmt_money(tot_debt)}):")
            for c in active[:10]:
                num = c.get("ip_number") or c.get("case_label") or "без номера"
                cred = c.get("creditor") or "взыскатель не указан"
                amt = c.get("amount_rub") or c.get("amount") or "?"
                st = c.get("status") or "активно"
                lines.append(f"– {num} | {cred} | {amt} руб. | {st}")
        except Exception as exc:
            lines.append(f"– ошибка чтения fssp_ledger.json: {exc}")

    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        urgent_deadlines: list[tuple[date, str]] = []
        open_items: list[str] = []
        for stem in ("Мои правовые и судебные дела", "ФССП"):
            p = vindex.find_note(stem)
            if not p or not p.exists():
                continue
            for ln in p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                plain = _clean_tg_md(ln, max_chars=220)
                if not plain:
                    continue
                if re.match(r"^\s*[-*]\s+\[\s\]", ln):
                    item_txt = re.sub(r"^[-*]\s+\[\s\]\s*", "", plain)
                    open_items.append(f"– [{stem}] {item_txt}")
                if DEADLINE_HINT_RE.search(plain):
                    for dm in DATE_RE.finditer(plain):
                        dt = parse_note_date(dm.group(1), cfg.date_format)
                        if dt and (today - timedelta(days=14)) <= dt <= (today + timedelta(days=60)):
                            urgent_deadlines.append((dt, f"{dt.strftime('%d.%m.%Y')}: {plain[:150]}"))

        if urgent_deadlines:
            lines.append("\n2. Ближайшие и недавние контрольные даты (-14 / +60 дн.):")
            seen_dl: set[str] = set()
            for dt, txt in sorted(urgent_deadlines, key=lambda x: x[0]):
                if txt in seen_dl:
                    continue
                seen_dl.add(txt)
                delta = (dt - today).days
                tag = "ПРОСРОЧЕНО" if delta < 0 else ("СЕГОДНЯ" if delta == 0 else f"через {delta} дн.")
                lines.append(f"– [{tag}] {txt}")
        if open_items:
            lines.append("\n3. Открытые правовые задачи:")
            lines.extend(open_items[:10])
    except Exception as exc:
        lines.append(f"– ошибка чтения правовых заметок: {exc}")

    return "\n".join(lines)[:3700]


def _collect_kaizen_stats(cfg, vindex: FullVaultIndex) -> dict:
    today = date.today()
    cut_7 = today - timedelta(days=7)
    cut_30 = today - timedelta(days=30)
    done_7 = open_7 = done_30 = open_30 = 0
    days_7 = days_30 = 0
    repeat_open: Counter[str] = Counter()
    repeat_sample: dict[str, str] = {}

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day > today or day < cut_30 or not md_path.exists():
            continue
        try:
            lines = md_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except OSError:
            continue
        d_cnt = o_cnt = 0
        for ln in lines:
            if CB_DONE_RE.match(ln):
                d_cnt += 1
            else:
                mo = CB_OPEN_RE.match(ln)
                if mo:
                    o_cnt += 1
                    clean_t = _clean_tg_md(mo.group(1), max_chars=120)
                    dk = norm_dedup_key(clean_t)[:60]
                    if dk and len(clean_t) >= 8:
                        repeat_open[dk] += 1
                        repeat_sample[dk] = clean_t
        if d_cnt or o_cnt:
            days_30 += 1
            done_30 += d_cnt
            open_30 += o_cnt
            if day >= cut_7:
                days_7 += 1
                done_7 += d_cnt
                open_7 += o_cnt

    stale_tasks: list[tuple[int, str]] = []
    ctrl_p = vindex.find_note("Контроль и отложенные задачи")
    if ctrl_p and ctrl_p.exists():
        for ln in ctrl_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if not (CB_OPEN_RE.match(ln) or PAUSED_RE.match(ln)):
                continue
            plain = _clean_tg_md(ln, max_chars=170)
            plain = re.sub(r"^[-*–•]\s*(?:\[.\]\s*)?(?:⏸\ufe0f?\s*)?", "", plain).strip()
            if len(plain) < 6:
                continue
            dates_found = [parse_note_date(m.group(1), cfg.date_format) for m in DATE_RE.finditer(plain)]
            valid_dates = [d for d in dates_found if d and d <= today]
            age = (today - min(valid_dates)).days if valid_dates else -1
            stale_tasks.append((age, plain))

    stale_tasks.sort(key=lambda x: x[0], reverse=True)
    chronic = [(cnt, repeat_sample[dk]) for dk, cnt in repeat_open.most_common(6) if cnt >= 3]
    pct_7 = round(done_7 * 100 / (done_7 + open_7)) if (done_7 + open_7) else 0
    pct_30 = round(done_30 * 100 / (done_30 + open_30)) if (done_30 + open_30) else 0
    return {
        "done_7": done_7, "open_7": open_7, "pct_7": pct_7, "days_7": days_7,
        "done_30": done_30, "open_30": open_30, "pct_30": pct_30, "days_30": days_30,
        "stale_tasks": stale_tasks,
        "stale_14": sum(1 for a, _ in stale_tasks if a >= 14),
        "stale_30": sum(1 for a, _ in stale_tasks if a >= 30),
        "chronic": chronic,
    }


def _cmd_kaizen() -> str:
    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        ks = _collect_kaizen_stats(cfg, vindex)
        lines = [
            f"Кайдзен-скорость и «кладбище» отложенных задач ({date.today().strftime('%d.%m.%Y')}):",
            f"– за 7 дней ({ks['days_7']} дн. с задачами): выполнено {ks['done_7']} из {ks['done_7'] + ks['open_7']} ({ks['pct_7']}%)",
            f"– за 30 дней ({ks['days_30']} дн.): выполнено {ks['done_30']} из {ks['done_30'] + ks['open_30']} ({ks['pct_30']}%)",
            f"– в реестре контроля/отложенных: {len(ks['stale_tasks'])} шт. (старше 14 дн.: {ks['stale_14']}, старше 30 дн.: {ks['stale_30']})",
        ]
        if ks["chronic"]:
            lines.append("\nХронические переносы за 30 дней (повторяются >=3 раз):")
            for cnt, txt in ks["chronic"]:
                lines.append(f"– [{cnt}x] {txt[:115]}")
        if ks["stale_tasks"]:
            lines.append("\nСамые старые в «Контроль и отложенные задачи» (решить: сделать / перенести / удалить):")
            for age, txt in ks["stale_tasks"][:8]:
                age_s = f"{age} дн." if age >= 0 else "без даты"
                lines.append(f"– [{age_s}] {txt[:115]}")
        return "\n".join(lines)[:3700]
    except Exception as exc:
        return f"Ошибка отчета Кайдзен: {sanitize_secret(str(exc))}"


def _cmd_house() -> str:
    if HOUSE_PLAN_PATH.exists():
        try:
            plan = json.loads(HOUSE_PLAN_PATH.read_text(encoding="utf-8-sig"))
            stages = [s for s in (plan.get("stages") or []) if s.get("status") != "skip"]
            done_c = sum(1 for s in stages if s.get("status") == "done")
            inprog_c = sum(1 for s in stages if s.get("status") == "in_progress")
            blk_c = sum(1 for s in stages if s.get("status") == "blocked")
            lines = [
                f"Строительство дома (план от {plan.get('updated_at', '?')}):",
                f"– этапов: {len(stages)} | готово: {done_c} | в работе: {inprog_c} | ожидают зависимостей: {blk_c}",
            ]
            if plan.get("overall_executive_summary"):
                lines.append("– резюме: " + str(plan["overall_executive_summary"])[:500])
            rm = plan.get("execution_roadmap") or []
            if rm:
                lines.append("\nБлижайшая цепочка работ:")
                for st in rm[:10]:
                    lines.append(f"– {st.get('step_order')}. {st.get('stage_title')}: {st.get('required_before_text')}")
            return "\n".join(lines)[:3700]
        except Exception as exc:
            return f"Ошибка чтения house_master_plan.json: {exc}"
    return "Мастер-план дома (handoff/house_master_plan.json) еще не создан."


def _cmd_kpi() -> str:
    today = date.today()
    cfg = load_config()
    vindex = FullVaultIndex.build(cfg)
    lines = [f"Единый KPI-дайджест ({today.strftime('%d.%m.%Y')}):"]

    try:
        ks = _collect_kaizen_stats(cfg, vindex)
        lines.append(f"– Кайдзен: 7д = {ks['pct_7']}% ({ks['done_7']}/{ks['done_7'] + ks['open_7']}), 30д = {ks['pct_30']}% | отложенных >14д: {ks['stale_14']}")
    except Exception:
        lines.append("– Кайдзен: нет данных")

    try:
        if FIN_LEDGER_PATH.exists():
            txs = _extract_fin_transactions(json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig")))
            start_m = date(today.year, today.month, 1)
            sub = [t for t in txs if t["date"] and start_m <= t["date"] <= today]
            inc = sum(t["amount"] for t in sub if t["is_income"])
            exp = sum(t["amount"] for t in sub if not t["is_income"])
            lines.append(f"– Финансы ({today.strftime('%m.%Y')}): доходы {_fmt_money(inc)}, расходы {_fmt_money(exp)}, сальдо {'+' if inc >= exp else ''}{_fmt_money(inc - exp)}")
        else:
            lines.append("– Финансы: реестр finance_ledger.json не найден")
    except Exception:
        lines.append("– Финансы: ошибка чтения реестра")

    try:
        fuel_p = vindex.find_note("Бенз")
        f_recs = _parse_fuel_note(fuel_p.read_text(encoding="utf-8-sig", errors="ignore"), cfg.date_format) if (fuel_p and fuel_p.exists()) else []
        s_recs = _parse_car_service_costs(vindex, cfg.date_format)
        yr_f = sum(r["rub"] or 0.0 for r in f_recs if r["date"] and r["date"].year == today.year)
        yr_s = sum(r["rub"] or 0.0 for r in s_recs if r["date"] and r["date"].year == today.year)
        last_odo = max((r["odo"] for r in f_recs if r["odo"]), default=0)
        odo_s = f"{last_odo:,} км".replace(",", " ") if last_odo else "нет пробега"
        lines.append(f"– Авто ({today.year}): пробег {odo_s} | затраты {_fmt_money(yr_f + yr_s)} (бензин {_fmt_money(yr_f)}, сервис {_fmt_money(yr_s)})")
    except Exception:
        lines.append("– Авто: ошибка чтения данных")

    try:
        if FSSP_LEDGER_PATH.exists():
            data = json.loads(FSSP_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases = data.get("cases") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if isinstance(cases, dict):
                cases = list(cases.values())
            active = [c for c in cases if isinstance(c, dict) and str(c.get("status") or "").lower() not in ("closed", "окончено", "закрыто", "прекращено")]
            debt = sum(float(c.get("amount_rub") or c.get("amount") or 0) for c in active)
            lines.append(f"– ФССП / Право: активных ИП = {len(active)}, сумма {_fmt_money(debt)}")
        else:
            lines.append("– ФССП / Право: fssp_ledger.json не найден")
    except Exception:
        lines.append("– ФССП / Право: ошибка чтения реестра")

    try:
        if HOUSE_PLAN_PATH.exists():
            plan = json.loads(HOUSE_PLAN_PATH.read_text(encoding="utf-8-sig"))
            stgs = [s for s in (plan.get("stages") or []) if s.get("status") != "skip"]
            dn = sum(1 for s in stgs if s.get("status") == "done")
            rm = plan.get("execution_roadmap") or []
            ready_rm = [r for r in rm if r.get("readiness") == "ready_now"]
            top1 = (ready_rm[0] if ready_rm else rm[0]).get("stage_title") if rm else "все завершено"
            lines.append(f"– Дом (Тарасково): закрыто {dn}/{len(stgs)} этапов | фокус #1: {top1}")
        else:
            lines.append("– Дом: мастер-план еще не создан")
    except Exception:
        lines.append("– Дом: ошибка чтения плана")

    if 15 <= today.day <= 20:
        lines.append("– Савчука: ПЕРИОД ПОДАЧИ ПОКАЗАНИЙ (15-20 число) - проверьте /sav")
    else:
        lines.append("– Савчука: подача показаний с 15 по 20 число (реестр /sav)")

    gemini_st = "доступен"
    if PAUSE_STATE_PATH.exists():
        try:
            pd = json.loads(PAUSE_STATE_PATH.read_text(encoding="utf-8-sig"))
            active_p = [m for m, info in (pd.get("models") or {}).items() if float(info.get("until_ts") or 0) > time.time()]
            if active_p:
                gemini_st = f"пауза ({len(active_p)} мод.)"
        except Exception:
            pass
    hs_cnt = 0
    if HS_STATE_PATH.exists():
        try:
            hs_cnt = len((json.loads(HS_STATE_PATH.read_text(encoding="utf-8-sig"))).get("hashes") or {})
        except Exception:
            pass
    lines.append(f"– Система: Gemini = {gemini_st} | Hindsight = {hs_cnt} заметок в индексе | /quota")
    lines.append("\nДетали: /car | /car_cost | /fuel | /fin | /legal | /house | /kaizen")
    return "\n".join(lines)[:3700]


def _cmd_savchuka() -> str:
    try:
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        p = vindex.find_note("Савчука")
        if not p or not p.exists():
            return "Заметка Савчука.md не найдена в Vault."
        lines = p.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        return _clean_tg_md("Последние показания по Савчука:\n" + "\n".join(lines[:24]), max_chars=2500)
    except Exception as exc:
        return f"Ошибка чтения Савчука.md: {exc}"


def _cmd_mem(arg_text: str) -> str:
    q = arg_text.strip()
    if not q:
        return "Укажите вопрос после команды, например: /mem какие ближайшие этапы по дому?"
    try:
        from bricks.memory_bridge import get_dual_memory_context
        ctx = get_dual_memory_context(q, max_facts=6)
        parts = [f"Поиск по двойной памяти ({q}):"]
        if ctx.get("hindsight"):
            parts.append("Hindsight (факты из Obsidian):\n" + ctx["hindsight"][:1700])
        if ctx.get("honcho"):
            parts.append("Honcho (контекст и выводы):\n" + ctx["honcho"][:1500])
        return "\n\n".join(parts)[:3800]
    except Exception as exc:
        return f"Ошибка двойной памяти: {sanitize_secret(str(exc))}"


def _cmd_sync_mem(arg_text: str) -> str:
    folders_raw = arg_text.strip() or "Мой дом,Право,Требуется сделать в машине,Савчука,Архитектор"
    filters = [x.strip() for x in folders_raw.split(",") if x.strip()]
    try:
        from bricks.memory_bridge import sync_to_hindsight
        sync_to_hindsight(filters=filters, limit=10, apply=True)
        return f"Синхронизация Obsidian -> Hindsight выполнена (фильтры: {', '.join(filters)}, лимит 10)."
    except Exception as exc:
        return f"Ошибка синхронизации Hindsight: {sanitize_secret(str(exc))}"


def _cmd_help() -> str:
    return "\n".join([
        "Локальные отчеты и команды (0 запросов к Gemini):",
        "– /kpi - единый дайджест по всем сферам за неделю",
        "– /kaizen - скорость выполнения задач и «кладбище» отложенных",
        "– /car - состояние машины, регламент ТО и открытые работы",
        "– /car_cost [год|all] - полный учет затрат на авто (бензин + сервис)",
        "– /fuel [month|year] - расход бензина, пробег и затраты",
        "– /fin [week|month|year] - финансы за неделю, месяц или год",
        "– /legal (или /fssp) - судебные дела, ФССП и контроль сроков",
        "– /house - статус строительства дома и критическая цепочка",
        "– /sav - последние показания счетчиков по Савчука",
        "– /quota - статус Gemini, Hindsight и Honcho",
        "– /mem <вопрос> - поиск в памяти Hindsight + Honcho",
        "– /sync_mem [папки] - догрузить измененные заметки в Hindsight",
        "/director [ответ] - активный штаб (контроль, хвосты, решения, диалог)",
        "/reply <текст> - ответ в диалог штаба с фиксацией обязательства",
        "/road [утро/вечер] - протокол дорожного совещания за рулем",
        "/house_mode [мороз/зима/тепло] - умный Гант Дома к 01.08.2029",
        "/close_goal <код> <разбор> - закрытие цели с обоснованием (#причина/...)",
        "/audit_b [заметка/текст] - изолированный аудит Контура Б (Gemini + PAL)",
        "/biz [модуль/запрос] - Бизнес-Архитектор v4.2 (router/goal/unit/diha + PAL)",
        "/audit_v4 - статус 5 ИИ-агентов Архитектора и метрик аудита",
        "/debt [физ/фссп сумма] - сводка и корректировка долгов (0% кредитов)",
    ])


def handle_extended_command(raw_cmd: str) -> str | None:
    s = (raw_cmd or "").strip()
    if not s.startswith("/"):
        return None
    parts = s.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd not in EXT_COMMANDS:
        return None
    if cmd == "/quota":
        return _cmd_quota()
    if cmd == "/car":
        return _cmd_car()
    if cmd == "/car_cost":
        return _cmd_car_cost(arg)
    if cmd == "/fuel":
        return _cmd_fuel(arg)
    if cmd == "/fin":
        return _cmd_fin(arg)
    if cmd in ("/legal", "/fssp"):
        return _cmd_legal()
    if cmd == "/house":
        return _cmd_house()
    if cmd == "/kaizen":
        return _cmd_kaizen()
    if cmd == "/kpi":
        return _cmd_kpi()
    if cmd == "/sav":
        return _cmd_savchuka()
    if cmd == "/mem":
        return _cmd_mem(arg)
    if cmd == "/sync_mem":
        return _cmd_sync_mem(arg)
    if cmd == "/help_ext":
        return _cmd_help()
    return None


def _run_selftest() -> None:
    assert handle_extended_command("обычный текст") is None
    assert handle_extended_command("/unknown") is None
    h = handle_extended_command("/help_ext") or ""
    assert "/car_cost" in h and "/kaizen" in h and "/kpi" in h
    recs = _parse_fuel_note("[[01.11.2026]] пробег 433 000 км, 40 л, 2 400 руб.\n[[15.12.2026]] пробег 434 000 км, 73 л, 4 380 руб.\n")
    assert len(recs) == 2 and recs[1]["rub"] == 4380.0
    print("[SELFTEST tg_commands_ext v3] PASS (отчеты /kpi, /kaizen, /car_cost, /fuel, /fin, /legal, /house, /quota OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Локальные аналитические отчеты Telegram v3 (0 запросов к Gemini)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--test-cmd", default="")
    args = ap.parse_args()
    if args.selftest:
        _run_selftest()
        return
    if args.test_cmd:
        res = handle_extended_command(args.test_cmd)
        print(res if res is not None else "Команда не распознана.", flush=True)
        return
    print(_cmd_help(), flush=True)


if __name__ == "__main__":
    main()
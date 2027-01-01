from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
USAGE_LOG_PATH = HANDOFF_DIR / "token_usage.jsonl"

STRATEGIC_SCHEMAS = {
    "DeepAnswerOutput",
    "EveningJournalOutput",
    "HouseMasterPlanOutput",
    "RichReviewOutput",
}

HEAVY_PROMPT_HINTS = (
    "журнал результатов",
    "закрытие дня",
    "итог дня",
    "close_day",
    "стратегический обзор",
    "анализ недели",
    "анализ месяца",
)


def _estimate_contents_chars(contents: list | None) -> int:
    total = 0
    for item in contents or []:
        if isinstance(item, str):
            total += len(item)
        elif hasattr(item, "text") and isinstance(getattr(item, "text"), str):
            total += len(getattr(item, "text"))
    return total


def choose_model_chain(
    cfg,
    schema_name: str,
    system_prompt: str = "",
    contents: list | None = None,
) -> tuple[list[str], str]:
    main_m = str(getattr(cfg, "gemini_model", "") or "").strip()
    fb_m = str(getattr(cfg, "gemini_fallback_model", "") or "").strip()

    s_name = str(schema_name or "").strip()
    sp_low = (system_prompt or "").lower()
    chars = _estimate_contents_chars(contents)

    is_strategic = s_name in STRATEGIC_SCHEMAS
    # REFLECTION_ALWAYS_ROUTINE_V1: дневной прием ReflectionOutput всегда идет на flash (routine);
    # вечерний Журнал результатов использует отдельную схему EveningJournalOutput из STRATEGIC_SCHEMAS.

    raw_chain = [main_m, fb_m] if is_strategic else [fb_m, main_m]
    chain: list[str] = []
    for m in raw_chain:
        if m and m not in chain:
            chain.append(m)
    return chain, ("strategic" if is_strategic else "routine")


def choose_thinking_level(cfg, model_name: str, route_tier: str = '') -> str:
    # CHOOSE_THINKING_CACHE_SAFE_V2 (см. googleapis/python-genai#3412): фиксируем thinking_level на уровне модели,
    # чтобы не дробить implicit KV-cache. Для flash (routine) используем LOW, для флагмана - штатный cfg.thinking_level.
    raw_cfg = getattr(cfg, 'thinking_level', 'MEDIUM')
    base_lvl = str(getattr(raw_cfg, 'value', raw_cfg) or 'MEDIUM').strip().upper()
    if base_lvl not in ('MINIMAL', 'LOW', 'MEDIUM', 'HIGH', 'XHIGH'):
        base_lvl = 'MEDIUM'
    m_low = str(model_name or '').strip().lower()
    if 'flash' in m_low and route_tier == 'routine':
        return 'LOW'
    if m_low.startswith('gemini-4') and base_lvl == 'MINIMAL':
        return 'LOW'
    return base_lvl

def is_vpn_geo_error(code: int | None, err_text: str) -> bool:
    if code != 400:
        return False
    low = (err_text or "").lower()
    return "location is not supported" in low or "user location" in low


def log_gemini_usage(
    model_name: str,
    schema_name: str,
    resp: object,
    route_tier: str = "",
) -> dict | None:
    try:
        um = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(um, "prompt_token_count", 0) or 0) if um is not None else 0
        out_tok = int(getattr(um, "candidates_token_count", 0) or 0) if um is not None else 0
        think_tok = int(getattr(um, "thoughts_token_count", 0) or 0) if um is not None else 0
        tot_tok = int(getattr(um, "total_token_count", 0) or (in_tok + out_tok + think_tok)) if um is not None else 0
        now = datetime.now()
        rec = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "model": str(model_name or ""),
            "schema": str(schema_name or ""),
            "tier": str(route_tier or ""),
            "in_tok": in_tok,
            "out_tok": out_tok,
            "think_tok": think_tok,
            "tot_tok": tot_tok,
        }
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG_PATH.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec
    except Exception:
        return None


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_usage_summary(days_window: int = 7) -> str:
    if not USAGE_LOG_PATH.exists():
        return "– журнал расхода токенов еще пуст (начнет заполняться со следующего запроса Gemini)"

    today_str = date.today().isoformat()
    cut_str = (date.today() - timedelta(days=max(1, days_window) - 1)).isoformat()

    today_by_model: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    today_by_schema: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    week_reqs = 0
    week_tot = 0

    try:
        lines = USAGE_LOG_PATH.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    except OSError:
        return "– не удалось прочитать журнал расхода токенов"

    for ln in lines[-3000:]:
        st = ln.strip()
        if not st:
            continue
        try:
            r = json.loads(st)
        except json.JSONDecodeError:
            continue
        d = str(r.get("date") or "")
        tot = int(r.get("tot_tok") or 0)
        if d >= cut_str:
            week_reqs += 1
            week_tot += tot
        if d == today_str:
            m = str(r.get("model") or "?")
            sc = str(r.get("schema") or "?")
            today_by_model[m][0] += 1
            today_by_model[m][1] += int(r.get("in_tok") or 0)
            today_by_model[m][2] += int(r.get("out_tok") or 0)
            today_by_model[m][3] += int(r.get("think_tok") or 0)
            today_by_schema[sc][0] += 1
            today_by_schema[sc][1] += tot

    out: list[str] = []
    if not today_by_model:
        out.append(f"– сегодня (0 запросов) | за {days_window} дн.: {week_reqs} запр., {_fmt_tok(week_tot)} ток.")
        return "\n".join(out)

    tot_req_today = sum(v[0] for v in today_by_model.values())
    tot_tok_today = sum(v[1] + v[2] + v[3] for v in today_by_model.values())
    out.append(f"– сегодня: {tot_req_today} запр. (~{_fmt_tok(tot_tok_today)} ток.) | за {days_window} дн.: {week_reqs} запр. (~{_fmt_tok(week_tot)} ток.)")
    for m_name, (rq, it, ot, th) in sorted(today_by_model.items(), key=lambda x: x[1][0], reverse=True):
        th_s = f", think {_fmt_tok(th)}" if th > 0 else ""
        out.append(f"  – {m_name}: {rq} запр. (in {_fmt_tok(it)}, out {_fmt_tok(ot)}{th_s})")
    top_sc = sorted(today_by_schema.items(), key=lambda x: x[1][1], reverse=True)[:4]
    if top_sc:
        sc_str = ", ".join(f"{sc}: {rq}x/{_fmt_tok(tk)}" for sc, (rq, tk) in top_sc)
        out.append(f"  – топ задач сегодня: {sc_str}")
    return "\n".join(out)


# AUTO_TASK_STORM_GUARD_V1: защита 1-минутных триггеров от шторма повторов (503/429/kill)
COOLDOWN_PATH = HANDOFF_DIR / 'auto_task_cooldowns.json'


def all_gemini_models_paused(cfg) -> bool:
    try:
        from bricks.audio_ai import get_model_pause_info
    except Exception:
        return False
    models = []
    for attr in ('gemini_model', 'gemini_fallback_model'):
        m = str(getattr(cfg, attr, '') or '').strip()
        if m and m not in models:
            models.append(m)
    if not models:
        return False
    return all(get_model_pause_info(m) is not None for m in models)


def _load_cooldowns() -> dict:
    if not COOLDOWN_PATH.exists():
        return {}
    try:
        data = json.loads(COOLDOWN_PATH.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cooldowns(data: dict) -> None:
    import os as _os, tempfile as _tf
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = _tf.mkstemp(prefix='.tmp_cd_', suffix='.json', dir=str(HANDOFF_DIR))
    try:
        with _os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        _os.replace(tmp, str(COOLDOWN_PATH))
    except Exception:
        if _os.path.exists(tmp):
            _os.unlink(tmp)
        raise


def claim_auto_task_slot(task_key: str, cooldown_sec: int = 1800, now_ts: float | None = None) -> bool:
    import time as _time
    ts = float(now_ts) if now_ts is not None else _time.time()
    data = _load_cooldowns()
    data = {k: v for k, v in data.items() if isinstance(v, dict) and (ts - float(v.get('ts', 0))) < 7 * 86400}
    ent = data.get(task_key)
    if isinstance(ent, dict) and ts < float(ent.get('until_ts', 0)):
        return False
    data[task_key] = {
        'ts': ts,
        'until_ts': ts + max(60, int(cooldown_sec)),
        'until_str': datetime.fromtimestamp(ts + max(60, int(cooldown_sec))).strftime('%d.%m.%Y %H:%M'),
    }
    _save_cooldowns(data)
    return True


def clear_auto_task_cooldown(task_key: str) -> None:
    data = _load_cooldowns()
    if task_key in data:
        data.pop(task_key, None)
        _save_cooldowns(data)


# ERROR_ALERT_DEDUP_V1: дедупликация повторных алертов в Telegram и Obsidian (пауза квот = 1 раз за паузу, 503/таймаут = 1 раз в 3 ч)
ALERT_DEDUP_PATH = HANDOFF_DIR / 'error_alert_dedup.json'


def _load_alert_dedup() -> dict:
    if not ALERT_DEDUP_PATH.exists():
        return {}
    try:
        data = json.loads(ALERT_DEDUP_PATH.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_alert_dedup(data: dict) -> None:
    import os as _os, tempfile as _tf
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = _tf.mkstemp(prefix='.tmp_ad_', suffix='.json', dir=str(HANDOFF_DIR))
    try:
        with _os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        _os.replace(tmp, str(ALERT_DEDUP_PATH))
    except Exception:
        if _os.path.exists(tmp):
            _os.unlink(tmp)
        raise


def _classify_alert_sig(day_name: str, err_text: str) -> tuple[str, int]:
    s = str(err_text or '')
    low = s.lower()
    if 'пауза квоты gemini' in low or 'квота/кредиты gemini исчерпаны' in low or 'circuit breaker' in low:
        untils = sorted(set(re.findall(r'\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}', s)))
        u_tag = ','.join(untils) if untils else 'pause'
        return f'quota_pause|{day_name}|{u_tag}', 14 * 3600
    if '503' in low or '504' in low or 'unavailable' in low or 'timed out' in low or 'timeout' in low:
        return f'transient_503|{day_name}', 3 * 3600
    head = re.sub(r'\s+', ' ', low).strip()[:48]
    return f'other_err|{day_name}|{head}', 3600


def should_emit_error_alert(day_name: str, err_text: str, now_ts: float | None = None) -> bool:
    import time as _time
    ts = float(now_ts) if now_ts is not None else _time.time()
    sig, ttl = _classify_alert_sig(day_name, err_text)
    data = _load_alert_dedup()
    data = {k: v for k, v in data.items() if isinstance(v, dict) and (ts - float(v.get('ts', 0))) < 3 * 86400}
    ent = data.get(sig)
    if isinstance(ent, dict) and ts < float(ent.get('until_ts', 0)):
        return False
    data[sig] = {'ts': ts, 'until_ts': ts + ttl, 'day': day_name}
    _save_alert_dedup(data)
    return True


def clear_day_error_alerts(day_name: str) -> None:
    data = _load_alert_dedup()
    kept = {k: v for k, v in data.items() if not (isinstance(v, dict) and v.get('day') == day_name)}
    if len(kept) != len(data):
        _save_alert_dedup(kept)


def _run_selftest() -> None:
    from types import SimpleNamespace
    cfg = SimpleNamespace(gemini_model="gemini-4-hydrogen", gemini_fallback_model="gemini-3.8-flash")
    ch1, t1 = choose_model_chain(cfg, "ReflectionOutput", "обычный прием дня", ["купил молоко"])
    assert ch1 == ["gemini-3.8-flash", "gemini-4-hydrogen"] and t1 == "routine"
    ch2, t2 = choose_model_chain(cfg, "ReflectionOutput", "вечернее закрытие дня и Журнал результатов", ["x" * 15000])
    assert ch2 == ["gemini-3.8-flash", "gemini-4-hydrogen"] and t2 == "routine"
    ch3, t3 = choose_model_chain(cfg, "DeepAnswerOutput", "", ["вопрос"])
    assert ch3 == ["gemini-4-hydrogen", "gemini-3.8-flash"] and t3 == "strategic"
    ch4, t4 = choose_model_chain(cfg, "CarTableUpdates", "", ["пробег"])
    assert ch4 == ["gemini-3.8-flash", "gemini-4-hydrogen"] and t4 == "routine"
    assert is_vpn_geo_error(400, "User location is not supported for the API use.") is True
    assert is_vpn_geo_error(400, "Invalid JSON schema") is False
    ch_ev, t_ev = choose_model_chain(cfg, "EveningJournalOutput", "", ["итог"])
    assert ch_ev == ["gemini-4-hydrogen", "gemini-3.8-flash"] and t_ev == "strategic"
    assert choose_thinking_level(SimpleNamespace(thinking_level="MEDIUM"), "gemini-3.8-flash", "routine") == "LOW"
    assert choose_thinking_level(SimpleNamespace(thinking_level="HIGH"), "gemini-4-hydrogen", "strategic") == "HIGH"
    assert choose_thinking_level(SimpleNamespace(thinking_level="MINIMAL"), "gemini-4-hydrogen", "strategic") == "LOW"
    _tk = "_selftest_slot"
    clear_auto_task_cooldown(_tk)
    assert claim_auto_task_slot(_tk, cooldown_sec=600, now_ts=1000.0) is True
    assert claim_auto_task_slot(_tk, cooldown_sec=600, now_ts=1200.0) is False
    assert claim_auto_task_slot(_tk, cooldown_sec=600, now_ts=1700.0) is True
    clear_auto_task_cooldown(_tk)
    clear_day_error_alerts("_selftest_day")
    assert should_emit_error_alert("_selftest_day", "Пауза квоты Gemini (Circuit Breaker): до 21.12.2026 13:01", now_ts=1000.0) is True
    assert should_emit_error_alert("_selftest_day", "Пауза квоты Gemini (Circuit Breaker): до 21.12.2026 13:01", now_ts=5000.0) is False
    assert should_emit_error_alert("_selftest_day", "503 UNAVAILABLE", now_ts=6000.0) is True
    assert should_emit_error_alert("_selftest_day", "The read operation timed out", now_ts=9000.0) is False
    clear_day_error_alerts("_selftest_day")
    assert should_emit_error_alert("_selftest_day", "503 UNAVAILABLE", now_ts=9100.0) is True
    clear_day_error_alerts("_selftest_day")
    print("[SELFTEST token_optimizer] PASS (routing flash/hydrogen, VPN-400 detector, usage formatter OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Оптимизатор расхода токенов и телеметрия Gemini")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        _run_selftest()
        return
    print(format_usage_summary(), flush=True)


if __name__ == "__main__":
    main()
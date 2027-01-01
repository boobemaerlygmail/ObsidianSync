from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.core_domain import CoreContext, PALGuard, strip_md
from bricks.product_core_config import load_core_profile, save_core_profile
from lego_core import atomic_write_text

# ==============================================================================
# OPERATOR_RHYTHM_ENGINE v1.0 (Релиз v7.4 — Этап 2, 0 PII)
# Адаптивная подстройка плана дня под реальный рабочий ритм и нагрузку оператора:
#   1. Универсальные режимы графика: standard_5_2, shift_1_2 (сутки через двое), shift_2_2.
#   2. Определение типа дня (смена / отсыпной / выходной / рабочий день) строго из JSON-профиля.
#   3. Адаптивный лимит главных дел дня (1..3) на основе типа дня, 14-дневной нагрузки и самочувствия.
#   4. Сортировка задач по совместимости с типом дня.
#   5. PAL-верификация всех границ и расчетов. 0 токенов, 0 PII.
# ==============================================================================

HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
RHYTHM_REPORT_MD = HANDOFF_DIR / "v74_stage2_rhythm_report.md"

HEAVY_PHYSICAL_OR_TRIP_RE = re.compile(
    r"\b(?:стройк\w*|сруб\w*|бревн\w*|фундамент\w*|шлифовк\w*|монтаж\w*|копать|пилить|"
    r"автосервис\w*|ремонт\s+машин\w*|замен[аеу]\s+масл\w*|шиномонтаж\w*|помыть\s+авто|"
    r"выехать|съездить|поездк\w*|в\s+сервис|на\s+участ\w*|на\s+дач\w*)\b",
    flags=re.IGNORECASE,
)

QUIET_DESK_OR_CALL_RE = re.compile(
    r"\b(?:алгоритм\w*|архитектур\w*|спецификац\w*|документ\w*|инструкц\w*|схем[аыу]\w*|"
    r"сверк\w*|расчет\w*|расчёт\w*|анализ\w*|план\w*|таблиц\w*|книг\w*|написать|позвонить|"
    r"напомнить|согласовать|заявлен\w*|записк\w*|договор\w*|иск\w*|жалоб\w*|претенз\w*)\b",
    flags=re.IGNORECASE,
)

ENERGY_SCORE_RE = re.compile(
    r"(?:самочувстви[ея]|энерги[яи]|day_rating)\s*(?:\([^)]*\))?\s*[:\-]\s*(\d+(?:[.,]\d+)?)",
    flags=re.IGNORECASE,
)

DEFAULT_WORK_RHYTHM: dict[str, Any] = {
    "mode": "standard_5_2",
    "anchor_work_date": "",
    "adaptive_wip_enabled": True,
    "min_mit": 1,
    "max_mit_cap": 3,
    "day_types": {
        "workday": {
            "label": "Рабочий день",
            "max_mit": 2,
            "focus_window_min": 60,
            "allow_heavy_physical": False,
            "guidance": "Сначала закрыть 1-2 главных дела в спокойное окно, затем текущие вопросы.",
        },
        "weekend": {
            "label": "Выходной день",
            "max_mit": 3,
            "focus_window_min": 120,
            "allow_heavy_physical": True,
            "guidance": "Подходит для крупных задач, выездов и домашних проектов без спешки.",
        },
        "shift_day": {
            "label": "Суточная смена",
            "max_mit": 2,
            "focus_window_min": 60,
            "allow_heavy_physical": False,
            "guidance": "Лучше брать 1-2 спокойные умственные задачи или звонки в свободное окно на смене, без тяжелой физики и лишних выездов.",
        },
        "recovery_day": {
            "label": "Отсыпной после смены",
            "max_mit": 2,
            "focus_window_min": 45,
            "allow_heavy_physical": False,
            "guidance": "Восстановительный день: не перегружать список, закрыть 1-2 самых важных дела и короткие дела по пути.",
        },
        "full_free_day": {
            "label": "Полноценный выходной",
            "max_mit": 3,
            "focus_window_min": 120,
            "allow_heavy_physical": True,
            "guidance": "Основной день для глубокой работы, поездок, ремонта, стройки и закрытия крупных этапов.",
        },
    },
}


def get_work_rhythm_config(profile: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    prof = profile if profile is not None else load_core_profile()
    raw = prof.get("work_rhythm") or {}
    merged = dict(DEFAULT_WORK_RHYTHM)
    merged.update({k: v for k, v in raw.items() if k != "day_types"})
    dt_map = dict(DEFAULT_WORK_RHYTHM["day_types"])
    if isinstance(raw.get("day_types"), dict):
        for k, v in raw["day_types"].items():
            if isinstance(v, dict):
                base_d = dict(dt_map.get(k) or {})
                base_d.update(v)
                dt_map[k] = base_d
    merged["day_types"] = dt_map
    return merged


def parse_anchor_date(raw_val: str) -> Optional[date]:
    s = (raw_val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def resolve_day_type(target_day: date, profile: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    wr = get_work_rhythm_config(profile)
    mode = str(wr.get("mode") or "standard_5_2").strip().lower()
    anchor = parse_anchor_date(str(wr.get("anchor_work_date") or ""))
    day_types = wr["day_types"]

    code = "workday"
    anchor_missing = False
    cycle_pos: Optional[int] = None

    if mode == "shift_1_2":
        if anchor is None:
            anchor_missing = True
            code = "workday"
        else:
            cycle_pos = (target_day - anchor).days % 3
            code = ("shift_day", "recovery_day", "full_free_day")[cycle_pos]
    elif mode == "shift_2_2":
        if anchor is None:
            anchor_missing = True
            code = "workday"
        else:
            cycle_pos = (target_day - anchor).days % 4
            code = "shift_day" if cycle_pos in (0, 1) else ("recovery_day" if cycle_pos == 2 else "full_free_day")
    else:
        code = "weekend" if target_day.weekday() >= 5 else "workday"

    meta = dict(day_types.get(code) or day_types["workday"])
    return {
        "date": str(target_day),
        "date_display": target_day.strftime("%d.%m.%Y"),
        "mode": mode,
        "code": code,
        "label": "График смен не привязан (задайте дату через /смена)" if anchor_missing else str(meta.get("label") or code),
        "anchor_missing": anchor_missing,
        "anchor_work_date": str(anchor) if anchor else "",
        "cycle_pos": cycle_pos,
        "base_max_mit": int(meta.get("max_mit") or 2),
        "focus_window_min": int(meta.get("focus_window_min") or 60),
        "allow_heavy_physical": bool(meta.get("allow_heavy_physical", True)),
        "guidance": (
            "Отправьте в Telegram команду /смена сегодня или /смена ДД.ММ.ГГГГ, чтобы привязать цикл сутки через двое."
            if anchor_missing
            else str(meta.get("guidance") or "")
        ),
    }


def read_today_energy_rating(day_path: Optional[Path]) -> Optional[float]:
    if not day_path or not day_path.exists():
        return None
    raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
    for ln in raw.splitlines():
        m = ENERGY_SCORE_RE.search(strip_md(ln))
        if m:
            try:
                val = float(m.group(1).replace(",", "."))
                if 1.0 <= val <= 10.0:
                    return val
            except ValueError:
                continue
    return None


def compute_adaptive_day_plan_limits(
    target_day: date,
    profile: Optional[dict[str, Any]] = None,
    operator_stats: Optional[dict[str, Any]] = None,
    day_path: Optional[Path] = None,
) -> dict[str, Any]:
    prof = profile if profile is not None else load_core_profile()
    wr = get_work_rhythm_config(prof)
    day_info = resolve_day_type(target_day, prof)

    min_mit = max(1, int(wr.get("min_mit") or 1))
    max_cap = min(3, max(min_mit, int(wr.get("max_mit_cap") or 3)))
    base_limit = min(max_cap, max(min_mit, int(day_info["base_max_mit"])))

    cal_last = ((prof.get("calibration") or {}).get("last_calibration") or {})
    if operator_stats:
        t14 = operator_stats.get("tasks_14d") or {}
        fa = operator_stats.get("focus_allocation_14d") or {}
        closure_pct = int(t14.get("closure_rate_pct") or cal_last.get("closure_rate_14d_pct") or 0)
        avg_dei = int(operator_stats.get("avg_dei_7d") or cal_last.get("avg_dei_7d") or 0)
        whirl_pct = int(fa.get("whirlwind_pct") or cal_last.get("whirlwind_14d_pct") or 0)
    else:
        closure_pct = int(cal_last.get("closure_rate_14d_pct") or 0)
        avg_dei = int(cal_last.get("avg_dei_7d") or 0)
        whirl_pct = int(cal_last.get("whirlwind_14d_pct") or 0)

    energy_today = read_today_energy_rating(day_path)

    effective_limit = base_limit
    reasons: list[str] = []

    if wr.get("adaptive_wip_enabled", True):
        if effective_limit > 2 and (closure_pct < 35 or avg_dei < 45 or whirl_pct >= 50):
            effective_limit = 2
            reasons.append("снижен с 3 до 2 по реальной нагрузке последних 14 дней")
        if energy_today is not None and energy_today <= 5.0 and effective_limit > 1:
            effective_limit = max(min_mit, effective_limit - 1)
            reasons.append(f"щадящий режим по самочувствию ({energy_today:g}/10)")
        elif day_info["code"] == "recovery_day" and avg_dei > 0 and avg_dei < 35 and effective_limit > 1:
            effective_limit = 1
            reasons.append("отсыпной день при сниженном ритме привычек — фокус на 1 главном деле")

    effective_limit = max(min_mit, min(max_cap, effective_limit))

    pal = PALGuard()
    pal.assert_check("limit_in_bounds", min_mit <= effective_limit <= max_cap)
    pal.assert_check("limit_not_exceeds_day_base", effective_limit <= base_limit)
    pal.assert_check("focus_window_positive", day_info["focus_window_min"] > 0)

    return {
        "day_info": day_info,
        "base_limit": base_limit,
        "effective_mit_limit": effective_limit,
        "energy_today": energy_today,
        "stats_used": {
            "closure_rate_14d_pct": closure_pct,
            "avg_dei_7d": avg_dei,
            "whirlwind_14d_pct": whirl_pct,
        },
        "adjustment_reasons": reasons,
        "pal_verification": pal.report(),
    }


def score_task_fit_for_day(task_text: str, day_info: dict[str, Any]) -> tuple[int, str]:
    clean = strip_md(task_text)
    is_heavy = bool(HEAVY_PHYSICAL_OR_TRIP_RE.search(clean))
    is_desk = bool(QUIET_DESK_OR_CALL_RE.search(clean))
    code = str(day_info.get("code") or "workday")

    if not day_info.get("allow_heavy_physical", True):
        if is_heavy:
            return -2, "лучше перенести на полноценный выходной"
        if is_desk and code == "shift_day":
            return 2, "удобно сделать в спокойное окно на смене"
        return 0, ""
    if is_heavy and code == "full_free_day":
        return 2, "хорошо подходит для полноценного выходного"
    return 0, ""


def set_shift_anchor_date(new_anchor: date, mode: Optional[str] = None, profile_path: Optional[Path] = None) -> dict[str, Any]:
    prof = load_core_profile(profile_path)
    wr = get_work_rhythm_config(prof)
    if mode:
        wr["mode"] = mode
    elif wr.get("mode") == "standard_5_2":
        wr["mode"] = "shift_1_2"
    wr["anchor_work_date"] = new_anchor.strftime("%Y-%m-%d")
    prof["work_rhythm"] = wr
    save_core_profile(prof, profile_path)
    return resolve_day_type(date.today(), prof)


def build_7day_rhythm_forecast(start_day: Optional[date] = None, profile: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    today = start_day or date.today()
    prof = profile if profile is not None else load_core_profile()
    days_ru = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    out: list[dict[str, Any]] = []
    for off in range(7):
        d = today + timedelta(days=off)
        lim = compute_adaptive_day_plan_limits(d, profile=prof)
        di = lim["day_info"]
        out.append({
            "date": d.strftime("%d.%m.%Y"),
            "weekday": days_ru[d.weekday()],
            "code": di["code"],
            "label": di["label"],
            "limit": lim["effective_mit_limit"],
            "focus_window_min": di["focus_window_min"],
        })
    return out


def render_rhythm_telegram(cfg: Any, vindex: Any, arg_text: str = "", ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    arg = (arg_text or "").strip().lower()

    if arg:
        target_anchor: Optional[date] = None
        if arg in ("сегодня", "today"):
            target_anchor = today
        elif arg in ("вчера", "yesterday"):
            target_anchor = today - timedelta(days=1)
        elif arg in ("завтра", "tomorrow"):
            target_anchor = today + timedelta(days=1)
        else:
            target_anchor = parse_anchor_date(arg)

        if target_anchor is None:
            return (
                "Не удалось распознать дату смены.\n"
                "Примеры команд:\n"
                "– /смена сегодня\n"
                "– /смена завтра\n"
                "– /смена 30.12.2026"
            )
        set_shift_anchor_date(target_anchor, mode="shift_1_2")
        try:
            from bricks.operator_intelligence_engine import build_optimal_day_plan
            build_optimal_day_plan(cfg, vindex, ref_day=today, write_notes=True)
        except Exception:
            pass
        header_note = f"Опорная дата суточной смены сохранена: {target_anchor.strftime('%d.%m.%Y')} (цикл сутки через двое). План на сегодня обновлен.\n\n"
    else:
        header_note = ""

    prof = load_core_profile()
    ctx = CoreContext.from_legacy(cfg, vindex, profile=prof, handoff_dir=HANDOFF_DIR)
    lim = compute_adaptive_day_plan_limits(today, profile=prof, day_path=ctx.find_day_note(today))
    di = lim["day_info"]
    fc = build_7day_rhythm_forecast(today, profile=prof)

    lines = [
        f"{header_note}Рабочий ритм и нагрузка ({today.strftime('%d.%m.%Y')})",
        f"– Сегодня: {di['label']}",
        f"– Лимит главных дел на сегодня: {lim['effective_mit_limit']} (окно спокойной работы: ~{di['focus_window_min']} мин)",
        f"– Рекомендация: {di['guidance']}",
    ]
    if lim["adjustment_reasons"]:
        lines.append(f"– Поправка по реальной нагрузке: {'; '.join(lim['adjustment_reasons'])}")

    if not di["anchor_missing"]:
        lines.append("\nГрафик на 7 дней:")
        for row in fc:
            lines.append(f"– {row['date']} ({row['weekday']}): {row['label']} — главных дел: до {row['limit']}")
    else:
        lines.append("\nЧтобы включить расчет цикла сутки через двое, отправьте:")
        lines.append("– /смена сегодня (если сегодня смена)")
        lines.append("– /смена завтра (если смена завтра)")
        lines.append("– /смена ДД.ММ.ГГГГ (любая дата ближайшей смены)")

    return "\n".join(lines)
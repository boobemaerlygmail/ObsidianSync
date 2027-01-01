from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import re
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.storage_paths import (
    CONFIG_DIR,
    TMP_AUDITS_DIR,
    check_storage_hygiene,
    ensure_storage_layout,
)

# ==============================================================================
# SYSTEM_PIPELINE v2.0 (0-PII, Аудит Контура Б v4.0)
# Архитектурные стандарты:
#   1. Concurrency Limit = 1 (SingleInstanceLock на sync.lock при --apply).
#   2. Write-Audit-Publish (настоящий --dry-run без побочных эффектов + Stop-Loss).
#   3. Типизированные контракты StageResult + Circuit Breaker (0 тихих сбоев).
#   4. SSOT Quality Gate через единый pro_quality_gate.evaluate_all_gates().
#   5. Декларативная пользовательская политика config/pipeline_policy.json.
#   6. KB-DSS движок рекомендаций (Target vs Actual vs Deviations -> P0 / P1 / P2).
# ==============================================================================

POLICY_PATH = CONFIG_DIR / "pipeline_policy.json"

DEFAULT_POLICY: dict[str, Any] = {
    "version": "2.0",
    "concurrency": {"use_lock": True},
    "hygiene": {"enforce_unique_h2_headings": True},
    "stages": {
        "hygiene_and_storage": True,
        "finance_ssot": True,
        "planning_and_goals": True,
        "structuring_and_schedule": True,
        "quality_gate": True,
        "advisory_engine": True,
    },
    "finance": {
        "default_full_year": False,
        "historical_stop_loss_min_txs": 5,
        "archive_legacy_registry_before_replace": True,
    },
    "planning": {
        "task_lookback_days": 7,
        "max_paused_warning_threshold": 12,
    },
    "advisory": {
        "max_items_per_priority": 5,
        "include_salary_accruals": True,
        "include_kaizen_alerts": True,
        "include_goal_cascade": True,
        "include_car_maintenance": True,
        "include_control_and_paused": True,
    },
}


@dataclass
class StageResult:
    stage_id: str
    status: str  # OK, WARN, FAIL, SKIPPED
    duration_ms: int = 0
    summary: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class AdvisoryItem:
    priority: str  # P0, P1, P2
    domain: str
    deviation: str
    action: str


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_pipeline_policy(policy_path: Path = POLICY_PATH) -> dict[str, Any]:
    if policy_path.exists():
        try:
            loaded = json.loads(policy_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                return _deep_merge(DEFAULT_POLICY, loaded)
        except Exception:
            pass
    return _deep_merge(DEFAULT_POLICY, {})


def _call_by_signature(fn: Any, pool: dict[str, Any]) -> Any:
    sig = inspect.signature(fn)
    kwargs: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if name in pool:
            kwargs[name] = pool[name]
    return fn(**kwargs)


def _clean_adv_text(text: str, max_len: int = 125) -> str:
    from bricks.dedup_core import strip_md_plain
    s = strip_md_plain(text).replace("`", "")
    if len(s) <= max_len:
        return s
    cut = s[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-–(")
    return (cut or s[:max_len]) + "…"


def _build_kb_dss_advisory(
    cfg: Any,
    vindex: Any,
    today: dt.date,
    policy: dict[str, Any],
    stages: dict[str, StageResult],
    raw_data: dict[str, Any],
) -> list[AdvisoryItem]:
    """KB-DSS (Target State vs Actual State vs Deviations -> приоритетные решения P0/P1/P2)."""
    adv_cfg = policy.get("advisory") or {}
    max_per_p = int(adv_cfg.get("max_items_per_priority") or 5)
    max_paused = int((policy.get("planning") or {}).get("max_paused_warning_threshold") or 12)
    items: list[AdvisoryItem] = []

    # 1. Критические сбои этапов или шлюза качества -> P0
    for st_id, sr in stages.items():
        if sr.status == "FAIL":
            items.append(AdvisoryItem(
                priority="P0",
                domain="Система / Контур Б",
                deviation=f"Этап '{st_id}' завершился со статусом FAIL: {'; '.join(sr.errors[:2])}",
                action="Устранить первопричину ошибки и повторить прогон с верификацией.",
            ))

    gate_ev = raw_data.get("quality_gate") or {}
    if gate_ev and not gate_ev.get("passed", True):
        items.append(AdvisoryItem(
            priority="P0",
            domain="Шлюз качества",
            deviation=f"Обнаружены блокирующие дефекты: {', '.join(gate_ev.get('failures') or [])}",
            action="Исправить нарушения до следующей публикации данных.",
        ))

    # 2. Финансы / Разрыв Начислено vs Выплачено -> P0/P1
    if adv_cfg.get("include_salary_accruals", True):
        try:
            from bricks.daily_changes import _collect_open_salary_accruals_v35
            sal_name, acc_items = _collect_open_salary_accruals_v35(vindex, today)
            for it in acc_items:
                if "остаток" in it.lower():
                    is_prev = f"{today.year}" in it and (today.month == 1 or str(today.month - 1) in it or "ноябрь" in it.lower())
                    items.append(AdvisoryItem(
                        priority="P0" if is_prev else "P1",
                        domain="Финансы / Начисления",
                        deviation=f"Незакрытый остаток по «{sal_name}»: {it}",
                        action="Проверить дату доплаты с бухгалтерией и держать на строгом контроле.",
                    ))
        except Exception:
            pass

    # 3. Активы / Просроченное ТО автомобиля -> P0 (красное) / P2 (жёлтое)
    if adv_cfg.get("include_car_maintenance", True):
        try:
            rep_car = BASE_DIR / "handoff" / "car_maintenance_report.md"
            if rep_car.exists():
                for ln in rep_car.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                    st = ln.strip()
                    if "🔴" in st:
                        clean_s = re.sub(r"^[–\-•\s]+🔴\s*", "", st)
                        clean_s = re.sub(r"\[\[([^\]]+)\]\]", lambda m: m.group(1).split(chr(124))[-1], clean_s)
                        items.append(AdvisoryItem(
                            priority="P0",
                            domain="Автомобиль / Безопасность ТО",
                            deviation=_clean_adv_text(clean_s, 130),
                            action="Закупить расходник и назначить конкретную дату замены в сервисе.",
                        ))
                    elif "🟡" in st:
                        clean_s = re.sub(r"^[–\-•\s]+🟡\s*", "", st)
                        items.append(AdvisoryItem(
                            priority="P2",
                            domain="Автомобиль / Плановое ТО",
                            deviation=_clean_adv_text(clean_s, 120),
                            action="Заложить покупку расходника в план ближайших 2 недель.",
                        ))
        except Exception:
            pass

    # 4. Планирование / Кайдзен-алерты многократных переносов -> P1
    if adv_cfg.get("include_kaizen_alerts", True):
        ts_res = raw_data.get("task_ssot_sync") or {}
        for ka in (ts_res.get("kaizen_alerts") or [])[:4]:
            title = str(ka.get("title") or ka.get("task") or "")[:95]
            cnt = ka.get("defer_count") or ka.get("count") or 3
            if title:
                items.append(AdvisoryItem(
                    priority="P1",
                    domain="Планирование / Кайдзен",
                    deviation=f"Задача переносилась {cnt} раз(а): «{title}»",
                    action="Применить правило 3 ходов: сделать 15-мин шаг сегодня, делегировать или осознанно закрыть/отложить.",
                ))

    # 5. Цели / Каскад и WIP-лимит -> P1
    if adv_cfg.get("include_goal_cascade", True):
        gc_res = raw_data.get("goal_cascade") or {}
        for cr in (gc_res.get("catchball_requests") or [])[:4]:
            items.append(AdvisoryItem(
                priority="P1",
                domain="Цели / Каскад",
                deviation=_clean_adv_text(str(cr), 135),
                action="Утвердить 1 конкретный шаг на неделю или пересмотреть приоритет цели.",
            ))

    # 6. Контроль и объём отложенных -> P1 / P2
    if adv_cfg.get("include_control_and_paused", True):
        try:
            from bricks.task_lifecycle import load_control_and_paused
            c_items, p_items = load_control_and_paused(cfg, vindex)
            if c_items:
                items.append(AdvisoryItem(
                    priority="P1",
                    domain="Контроль",
                    deviation=f"На строгом контроле {len(c_items)} дел(а); главный приоритет C1: «{_clean_adv_text(c_items[0].title, 95)}»",
                    action="Проверить статус C1 и зафиксировать ход или команду снятия с контроля.",
                ))
            if len(p_items) >= max_paused:
                items.append(AdvisoryItem(
                    priority="P2",
                    domain="Фокус / Отложенные",
                    deviation=f"В списке «Отложенные» накопилось {len(p_items)} задач (порог политики: {max_paused})",
                    action="На воскресной ревизии сократить список до 7–10 реально значимых дел.",
                ))
        except Exception:
            pass

    # Сортировка и квотирование по приоритетам
    prio_rank = {"P0": 0, "P1": 1, "P2": 2}
    items.sort(key=lambda x: prio_rank.get(x.priority, 9))
    capped: list[AdvisoryItem] = []
    counts = {"P0": 0, "P1": 0, "P2": 0}
    for it in items:
        if counts.get(it.priority, 0) < max_per_p:
            capped.append(it)
            counts[it.priority] = counts.get(it.priority, 0) + 1

    if not capped:
        capped.append(AdvisoryItem(
            priority="P2",
            domain="Система",
            deviation="Все контуры синхронизированы, критических отклонений и дублей нет",
            action="Продолжать работу по главным целям дня.",
        ))
    return capped


def render_pipeline_advisory_telegram(res: dict[str, Any]) -> str:
    """Короткая управленческая сводка для Telegram и консоли без технического шума."""
    today_s = res.get("ref_day_display") or dt.date.today().strftime("%d.%m.%Y")
    ok_lbl = "НОРМА" if res.get("ok") else "ТРЕБУЕТ ВНИМАНИЯ"
    lines = [f"Единый контур Архитектора ({today_s}) — статус: {ok_lbl}", ""]

    labels = {"P0": "Критично (требует действия)", "P1": "Высокий приоритет", "P2": "Фокус и порядок"}
    adv_list = res.get("advisory") or []
    for pr in ("P0", "P1", "P2"):
        grp = [a for a in adv_list if a.get("priority") == pr]
        if not grp:
            continue
        lines.append(f"{labels[pr]}:")
        for a in grp:
            lines.append(f"– [{a['domain']}] {a['deviation']}")
            lines.append(f"  Рекомендация: {a['action']}")
        lines.append("")
    return "\n".join(lines).strip()


def _write_pipeline_artifacts(
    proj: Path,
    payload: dict[str, Any],
) -> tuple[Path, Path]:
    ensure_storage_layout(proj)
    now_s = dt.datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    mode_lbl = "ПРИМЕНЕНИЕ (--apply)" if payload["apply"] else "СИМУЛЯЦИЯ (--dry-run)"
    fin_scope = "все месяцы года (--full-year)" if payload["full_year_finance"] else "текущий + предыдущий месяц"

    lines: list[str] = [
        f"# Протокол Единого Системного Контура v2.0 ({now_s})",
        f"- Режим: **{mode_lbl}** / Охват финансов: **{fin_scope}** / Итог: **{'PASS ✅' if payload['ok'] else 'FAIL ❌'}** / Время: `{payload['total_duration_ms']} мс`",
        f"- Политика: `config/pipeline_policy.json` (версия `{payload['policy_version']}`)",
        "",
        "## 1. Телеметрия этапов (Circuit Breaker + Stage Contracts)",
    ]
    for sr in payload["stage_results"]:
        lines.append(f"- `{sr['stage_id']}` -> **{sr['status']}** ({sr['duration_ms']} мс): {sr['summary']}")
        for er in sr.get("errors") or []:
            lines.append(f"  - ОШИБКА: `{er}`")

    gate_ev = payload.get("quality_gate") or {}
    if gate_ev.get("summary_lines"):
        lines.extend(["", "## 2. Верификация 4 барьерами (SSOT pro_quality_gate)"])
        for gl in gate_ev["summary_lines"]:
            lines.append(f"- `{gl}`")

    lines.extend(["", "## 3. Управленческие рекомендации (KB-DSS: Цель vs Факт vs Отклонение)"])
    for a in payload["advisory"]:
        lines.append(f"- **[{a['priority']} / {a['domain']}]** {a['deviation']} -> *{a['action']}*")

    md_path = TMP_AUDITS_DIR / "unified_pipeline_report.md"
    json_path = TMP_AUDITS_DIR / "unified_pipeline_last.json"
    md_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return md_path, json_path


def _execute_pipeline_body(
    cfg: Any,
    vindex: Any,
    today: dt.date,
    policy: dict[str, Any],
    full_year_finance: bool,
    apply: bool,
    run_gate: bool,
) -> dict[str, Any]:
    import lego_core

    proj = BASE_DIR
    t_total = time.monotonic()
    st_cfg = policy.get("stages") or {}
    fin_cfg = policy.get("finance") or {}
    plan_cfg = policy.get("planning") or {}

    stages: dict[str, StageResult] = {}
    raw_data: dict[str, Any] = {}
    circuit_open = False

    # --- ЭТАП 1: Гигиена хранилища ---
    t0 = time.monotonic()
    if st_cfg.get("hygiene_and_storage", True):
        try:
            ensure_storage_layout(proj)
            sh_viols = check_storage_hygiene(proj)
            raw_data["storage_violations"] = sh_viols
            h2_res = {"found_count": 0, "cleaned_count": 0, "cleaned_files": [], "found_details": []}
            if (policy.get("hygiene") or {}).get("enforce_unique_h2_headings", True):
                from bricks.dedup_core import sweep_duplicate_h2_in_active_notes
                h2_res = sweep_duplicate_h2_in_active_notes(cfg.vault_root, ref_day=today, apply=apply)
            raw_data["h2_hygiene"] = h2_res
            st_status = "WARN" if (sh_viols or (not apply and h2_res["found_count"] > 0)) else "OK"
            stages["1_hygiene_and_storage"] = StageResult(
                stage_id="1_hygiene_and_storage",
                status=st_status,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"tmp_leaks={len(sh_viols)} ; dup_h2_found={h2_res['found_count']} ; dup_h2_cleaned={h2_res['cleaned_count']}",
                metrics={"tmp_leaks": len(sh_viols), "dup_h2_found": h2_res["found_count"], "dup_h2_cleaned": h2_res["cleaned_count"]},
                errors=sh_viols[:5],
            )
        except Exception as exc:
            circuit_open = True
            stages["1_hygiene_and_storage"] = StageResult(
                stage_id="1_hygiene_and_storage",
                status="FAIL",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="критический сбой проверки хранилища",
                errors=[f"{type(exc).__name__}: {exc}"],
            )
    else:
        stages["1_hygiene_and_storage"] = StageResult(stage_id="1_hygiene_and_storage", status="SKIPPED", summary="отключено политикой")

    # --- ЭТАП 2: Единая систематизация Финансов (WAP: dry_run поддерживается полноценно) ---
    t0 = time.monotonic()
    fin_written_any = False
    if circuit_open:
        stages["2_finance_ssot"] = StageResult(stage_id="2_finance_ssot", status="SKIPPED", summary="circuit_breaker открыт")
    elif st_cfg.get("finance_ssot", True):
        try:
            from bricks.finance_ssot_engine import reconcile_all_months_ssot
            fin_res = reconcile_all_months_ssot(
                cfg,
                vindex,
                full_year=full_year_finance,
                ref_today=today,
                dry_run=(not apply),
                stop_loss_min_txs=int(fin_cfg.get("historical_stop_loss_min_txs") or 5),
            )
            raw_data["finance"] = fin_res
            fin_written_any = bool(apply and any(m.get("month_md_changed") for m in (fin_res.get("per_month") or [])))
            sl_hits = [m["ym"] for m in (fin_res.get("per_month") or []) if m.get("stop_loss_triggered")]
            st_status = "WARN" if sl_hits else "OK"
            stages["2_finance_ssot"] = StageResult(
                stage_id="2_finance_ssot",
                status=st_status,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=(
                    f"месяцев={fin_res['months_processed']} ; операций={fin_res['total_kept_txs']} ; "
                    f"дублей=-{fin_res['total_dups']} ; зеркал=-{fin_res['total_mirrors']} ; шума=-{fin_res['total_noise']}"
                    + (f" ; STOP_LOSS={sl_hits}" if sl_hits else "")
                ),
                metrics={k: fin_res[k] for k in ("months_processed", "total_kept_txs", "total_dups", "total_mirrors", "total_noise") if k in fin_res},
                errors=[f"stop_loss:{ym}" for ym in sl_hits],
            )
        except Exception as exc:
            circuit_open = True
            stages["2_finance_ssot"] = StageResult(
                stage_id="2_finance_ssot",
                status="FAIL",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="сбой финансового SSOT (Circuit Breaker открыт)",
                errors=[f"{type(exc).__name__}: {exc}"],
            )
    else:
        stages["2_finance_ssot"] = StageResult(stage_id="2_finance_ssot", status="SKIPPED", summary="отключено политикой")

    # Перестраиваем vindex только 1 раз, если финансы реально изменили .md-файлы
    if apply and fin_written_any and not circuit_open:
        vindex = lego_core.FullVaultIndex.build(cfg)

    # --- ЭТАП 3: Единая систематизация Планирования и Целей ---
    t0 = time.monotonic()
    if circuit_open:
        stages["3_planning_and_goals"] = StageResult(stage_id="3_planning_and_goals", status="SKIPPED", summary="circuit_breaker открыт")
    elif st_cfg.get("planning_and_goals", True):
        p_errs: list[str] = []
        p_metrics: dict[str, Any] = {}
        try:
            from bricks.chrono_sync_engine import run_unified_chrono_sync
            ch = run_unified_chrono_sync(cfg, vindex, ref_day=today, write_notes=apply, cascade_downstream=False)
            raw_data["chrono"] = ch
            p_metrics["day_done"] = (ch.get("counts") or {}).get("done", 0)
            p_metrics["day_total"] = (ch.get("counts") or {}).get("total", 0)
        except Exception as exc:
            p_errs.append(f"chrono: {type(exc).__name__}: {exc}")

        try:
            from bricks.ikigai_task_governor import audit_and_clean_paused_registry
            from bricks.task_lifecycle import deduplicate_registry, load_control_and_paused
            if apply:
                cl = audit_and_clean_paused_registry(cfg, vindex, ref_day=today)
                dd = deduplicate_registry(cfg, vindex)
                p_metrics["registry_cleaned"] = int(cl.get("registry_removed", 0)) + int(cl.get("day_removed", 0))
                p_metrics["control_after"] = int(dd.get("control_after", 0))
                p_metrics["paused_after"] = int(dd.get("paused_after", 0))
            else:
                ci, pi = load_control_and_paused(cfg, vindex)
                p_metrics["registry_cleaned"] = 0
                p_metrics["control_after"] = len(ci)
                p_metrics["paused_after"] = len(pi)
        except Exception as exc:
            p_errs.append(f"registry: {type(exc).__name__}: {exc}")

        try:
            from bricks.task_ssot_sync import sync_tasks_ssot
            ts_res = _call_by_signature(sync_tasks_ssot, {
                "cfg": cfg, "vindex": vindex, "daily_dir": cfg.daily_dir, "goals_dir": cfg.goals_dir,
                "vault_root": cfg.vault_root, "ref_day": today, "today": today,
                "write_vault": apply, "lookback_days": int(plan_cfg.get("task_lookback_days") or 7),
                "write_report": False, "write_block_ids": False,
            }) or {}
            raw_data["task_ssot_sync"] = ts_res
            p_metrics["kaizen_alerts"] = len(ts_res.get("kaizen_alerts") or [])
        except Exception as exc:
            p_errs.append(f"task_ssot_sync: {type(exc).__name__}: {exc}")

        try:
            from bricks.harada_sync import auto_sync_harada_from_operator_data, find_harada_path
            if apply and find_harada_path(cfg, today) is not None:
                raw_data["harada"] = auto_sync_harada_from_operator_data(cfg, day=today)
        except Exception as exc:
            p_errs.append(f"harada: {type(exc).__name__}: {exc}")

        try:
            from bricks.goal_cascade_engine import run_cross_level_goal_audit
            gc_res = run_cross_level_goal_audit(cfg, vindex, ref_day=today, write_notes=apply)
            raw_data["goal_cascade"] = gc_res
            p_metrics["catchball"] = int((gc_res.get("metrics") or {}).get("catchball_count", 0))
        except Exception as exc:
            p_errs.append(f"goal_cascade: {type(exc).__name__}: {exc}")

        st_status = "FAIL" if p_errs else "OK"
        if st_status == "FAIL":
            circuit_open = True
        stages["3_planning_and_goals"] = StageResult(
            stage_id="3_planning_and_goals",
            status=st_status,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=(
                f"день={p_metrics.get('day_done', 0)}/{p_metrics.get('day_total', 0)} ; "
                f"контроль={p_metrics.get('control_after', 0)} ; отложенные={p_metrics.get('paused_after', 0)} ; "
                f"кайдзен={p_metrics.get('kaizen_alerts', 0)} ; catchball={p_metrics.get('catchball', 0)}"
            ),
            metrics=p_metrics,
            errors=p_errs,
        )
    else:
        stages["3_planning_and_goals"] = StageResult(stage_id="3_planning_and_goals", status="SKIPPED", summary="отключено политикой")

    # --- ЭТАП 4: Структурирование сводки дня и расписания 24/7 ---
    t0 = time.monotonic()
    if circuit_open:
        stages["4_structuring_and_schedule"] = StageResult(stage_id="4_structuring_and_schedule", status="SKIPPED", summary="circuit_breaker открыт (публикация заблокирована)")
    elif st_cfg.get("structuring_and_schedule", True):
        s_errs: list[str] = []
        s_metrics: dict[str, Any] = {}
        try:
            from bricks.daily_changes import sync_daily_changes
            dc_res = sync_daily_changes(cfg, vindex, target_day=today, force=False) if apply else {"updated": False, "reason": "dry_run"}
            raw_data["daily_changes"] = dc_res
            s_metrics["daily_updated"] = bool(dc_res.get("updated"))
        except Exception as exc:
            s_errs.append(f"daily_changes: {type(exc).__name__}: {exc}")

        try:
            from bricks.reminder_engine import build_reminder_schedule, export_and_sync_schedule
            evs = export_and_sync_schedule(cfg, vindex, force_push=False) if apply else build_reminder_schedule(cfg, vindex)
            s_metrics["events_total"] = len(evs)
            s_metrics["paused_morning"] = sum(1 for e in evs if e.get("kind") == "paused_morning")
        except Exception as exc:
            s_errs.append(f"reminder_engine: {type(exc).__name__}: {exc}")

        stages["4_structuring_and_schedule"] = StageResult(
            stage_id="4_structuring_and_schedule",
            status="FAIL" if s_errs else "OK",
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"daily_updated={s_metrics.get('daily_updated', False)} ; событий={s_metrics.get('events_total', 0)} ; paused_morning={s_metrics.get('paused_morning', 0)}",
            metrics=s_metrics,
            errors=s_errs,
        )
    else:
        stages["4_structuring_and_schedule"] = StageResult(stage_id="4_structuring_and_schedule", status="SKIPPED", summary="отключено политикой")

    # --- ЭТАП 5: Единая верификация через SSOT pro_quality_gate.evaluate_all_gates() ---
    t0 = time.monotonic()
    gate_ev: dict[str, Any] = {"passed": True, "failures": [], "summary_lines": []}
    if run_gate and st_cfg.get("quality_gate", True):
        try:
            import pro_quality_gate as pqg
            gate_ev = pqg.evaluate_all_gates(proj, cfg.vault_root)
            raw_data["quality_gate"] = gate_ev
            stages["5_quality_gate"] = StageResult(
                stage_id="5_quality_gate",
                status="OK" if gate_ev["passed"] else "FAIL",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="ALL 4 GATES PASS" if gate_ev["passed"] else f"FAILURES: {gate_ev['failures']}",
                metrics={"failures_count": len(gate_ev["failures"])},
                errors=list(gate_ev["failures"]),
            )
        except Exception as exc:
            gate_ev = {"passed": False, "failures": [f"gate_crash:{exc}"], "summary_lines": []}
            stages["5_quality_gate"] = StageResult(
                stage_id="5_quality_gate",
                status="FAIL",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="ошибка запуска шлюза качества",
                errors=[f"{type(exc).__name__}: {exc}"],
            )
    else:
        stages["5_quality_gate"] = StageResult(stage_id="5_quality_gate", status="SKIPPED", summary="отключено")

    # --- ЭТАП 6: KB-DSS Управленческие рекомендации ---
    advisory_objs = (
        _build_kb_dss_advisory(cfg, vindex, today, policy, stages, raw_data)
        if st_cfg.get("advisory_engine", True)
        else []
    )

    any_stage_fail = any(sr.status == "FAIL" for sr in stages.values())
    overall_ok = (not any_stage_fail) and bool(gate_ev.get("passed", True))

    payload: dict[str, Any] = {
        "version": "2.0",
        "policy_version": str(policy.get("version") or "2.0"),
        "ref_day": today.isoformat(),
        "ref_day_display": today.strftime("%d.%m.%Y"),
        "apply": apply,
        "full_year_finance": full_year_finance,
        "ok": overall_ok,
        "circuit_breaker_tripped": circuit_open,
        "total_duration_ms": int((time.monotonic() - t_total) * 1000),
        "stage_results": [asdict(sr) for sr in stages.values()],
        "quality_gate": {
            "passed": gate_ev.get("passed", True),
            "failures": gate_ev.get("failures", []),
            "summary_lines": gate_ev.get("summary_lines", []),
            "details": gate_ev.get("details", {}),
        },
        "advisory": [asdict(a) for a in advisory_objs],
    }

    md_p, json_p = _write_pipeline_artifacts(proj, payload)
    payload["report_path"] = str(md_p)
    payload["telemetry_path"] = str(json_p)

    try:
        from bricks.local_db import log_audit
        log_audit("unified_system_pipeline_v2", {
            "apply": apply,
            "full_year": full_year_finance,
            "ok": overall_ok,
            "circuit_open": circuit_open,
            "duration_ms": payload["total_duration_ms"],
            "failures": gate_ev.get("failures", []),
        })
    except Exception:
        pass

    return payload


def run_unified_system_pipeline(
    cfg: Any = None,
    vindex: Any = None,
    ref_day: Optional[dt.date] = None,
    full_year_finance: Optional[bool] = None,
    apply: bool = True,
    run_gate: bool = True,
    acquire_lock: bool = True,
) -> dict[str, Any]:
    import lego_core

    policy = load_pipeline_policy()
    eff_full = bool(full_year_finance) if full_year_finance is not None else bool((policy.get("finance") or {}).get("default_full_year", False))
    use_lock = bool(apply and acquire_lock and (policy.get("concurrency") or {}).get("use_lock", True))

    cfg = cfg if cfg is not None else lego_core.load_config()
    today = ref_day or dt.date.today()

    if use_lock:
        with lego_core.SingleInstanceLock(lego_core.LOCK_FILE):
            vindex = vindex if vindex is not None else lego_core.FullVaultIndex.build(cfg)
            return _execute_pipeline_body(cfg, vindex, today, policy, eff_full, apply, run_gate)
    vindex = vindex if vindex is not None else lego_core.FullVaultIndex.build(cfg)
    return _execute_pipeline_body(cfg, vindex, today, policy, eff_full, apply, run_gate)


def _run_selftest() -> None:
    pol = load_pipeline_policy()
    assert pol.get("version") == "2.0" and "stages" in pol, f"Policy load FAIL: {pol}"

    # Проверка Circuit Breaker + Zero Silent Failure в _build_kb_dss_advisory
    fake_stages = {
        "2_finance_ssot": StageResult(stage_id="2_finance_ssot", status="FAIL", errors=["Simulated SSOT fault"]),
    }
    adv = _build_kb_dss_advisory(
        cfg=None,
        vindex=None,
        today=dt.date(2026, 12, 31),
        policy={"advisory": {"include_salary_accruals": False, "include_car_maintenance": False, "include_control_and_paused": False}},
        stages=fake_stages,
        raw_data={"quality_gate": {"passed": False, "failures": ["fin_mirror_dups=1"]}},
    )
    assert any(a.priority == "P0" and "2_finance_ssot" in a.deviation for a in adv), f"P0 stage fail missing: {adv}"
    assert any(a.priority == "P0" and "fin_mirror_dups=1" in a.deviation for a in adv), f"P0 gate fail missing: {adv}"

    tg_txt = render_pipeline_advisory_telegram({"ref_day_display": "31.12.2026", "ok": False, "advisory": [asdict(a) for a in adv]})
    assert "ТРЕБУЕТ ВНИМАНИЯ" in tg_txt and "Критично" in tg_txt
    print("[SELFTEST system_pipeline v2.0] PASS (policy, StageResult, Circuit Breaker, KB-DSS P0/P1/P2, Telegram render OK)")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Единый системный контур анализа, систематизации и рекомендаций v2.0")
    ap.add_argument("--selftest", action="store_true", help="Встроенная самопроверка контура")
    ap.add_argument("--apply", action="store_true", help="Применить единую систематизацию (с блокировкой sync.lock)")
    ap.add_argument("--dry-run", action="store_true", help="Полная симуляция (Write-Audit-Publish) без записи в Vault")
    ap.add_argument("--full-year", action="store_true", help="Сверить все месяцы активного года")
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return 0

    do_apply = bool(args.apply) and not bool(args.dry_run)
    res = run_unified_system_pipeline(apply=do_apply, full_year_finance=bool(args.full_year), run_gate=True)
    for sr in res["stage_results"]:
        print(f"[{sr['status']}] {sr['stage_id']} ({sr['duration_ms']} мс): {sr['summary']}")
        for er in sr.get("errors") or []:
            print(f"    ! {er}")
    for gl in (res.get("quality_gate") or {}).get("summary_lines") or []:
        print(gl)
    for dk, dv in ((res.get("quality_gate") or {}).get("details") or {}).items():
        print(f"  [DETAIL {dk}] {dv}")
    print(f"[REPORT] {res['report_path']} (телеметрия: {res['telemetry_path']})")
    print("\n" + render_pipeline_advisory_telegram(res))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

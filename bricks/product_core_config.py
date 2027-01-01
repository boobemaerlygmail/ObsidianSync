from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.core_domain import MONTHS_RU
from lego_core import atomic_write_text

# ==============================================================================
# PRODUCT_CORE_CONFIG v1.1 (Релиз v7.1 — 100% чистый слой конфигурации, 0 PII)
# Поддерживает 3 стартовых пресета для тиражирования [ЯДРА] и чистый старт на пустом Vault
# (включая корректную работу на границе года 20–31 декабря).
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
ACTIVE_PROFILE_PATH = HANDOFF_DIR / "product_core_profile.json"
TEMPLATE_PROFILE_PATH = HANDOFF_DIR / "product_core_profile.template.json"

STARTER_PRESETS: dict[str, dict[str, Any]] = {
    "entrepreneur": {
        "label": "Предприниматель / Создание продукта",
        "max_concurrent_wigs": 3,
        "max_daily_mit": 3,
        "primary_domains": ["core_product", "finance_freedom", "home_assets"],
    },
    "executive_personal": {
        "label": "Руководитель + личные стратегические проекты",
        "max_concurrent_wigs": 3,
        "max_daily_mit": 3,
        "primary_domains": ["core_product", "home_assets", "finance_freedom"],
    },
    "expert_freelance": {
        "label": "Эксперт / Консультант / Фрилансер",
        "max_concurrent_wigs": 2,
        "max_daily_mit": 3,
        "primary_domains": ["core_product", "finance_freedom", "health_discipline"],
    },
}


def build_universal_template_profile(preset: str = "entrepreneur") -> dict[str, Any]:
    pr = STARTER_PRESETS.get(preset, STARTER_PRESETS["entrepreneur"])
    return {
        "schema_version": "8.0",
        "profile_id": f"universal_template_{preset}",
        "preset": preset,
        "available_presets": {k: v["label"] for k, v in STARTER_PRESETS.items()},
        "operator": {
            "display_name": "Оператор",
            "age_horizons": [90, 70, 55],
            "anchor_horizon_age": 55,
            "anchor_horizon_date": "2035-01-01",
            "quiet_hours": {"start": "22:00", "end": "05:50"},
            "protected_rest_hours_per_week": 10,
        },
        "work_rhythm": {
            "mode": "standard_5_2",
            "anchor_work_date": "",
            "adaptive_wip_enabled": True,
            "min_mit": 1,
            "max_mit_cap": 3,
        },
        "limits_and_rules": {
            "max_concurrent_wigs": pr["max_concurrent_wigs"],
            "max_daily_mit": pr["max_daily_mit"],
            "stagnation_warn_days": 4,
            "stagnation_alert_days": 7,
            "no_loss_operator_marks": True,
            "auto_delete_disabled": True,
            "zero_token_core": True,
        },
        "vault_structure": {
            "daily_dir": "Дневник",
            "goals_dir": "Цели",
            "finance_dir": "Финансы",
            "harada_dir": "Харада",
            "templates_dir": "Шаблоны",
            "date_format": "%d.%m.%Y",
        },
        "life_domains": {
            "core_product": {
                "name": "Главный проект / Бизнес",
                "wig_eligible": True,
                "keywords": ["проект", "продукт", "бизнес", "компания", "клиент", "выручка", "система", "алгоритм"],
            },
            "home_assets": {
                "name": "Дом и инфраструктура",
                "wig_eligible": True,
                "keywords": ["дом", "ремонт", "строительство", "участок", "отопление", "электрика", "смета"],
            },
            "finance_freedom": {
                "name": "Финансовая устойчивость",
                "wig_eligible": True,
                "keywords": ["финансы", "резерв", "бюджет", "доход", "расход", "инвестиции", "долг", "капитал"],
            },
            "health_discipline": {
                "name": "Здоровье и дисциплина",
                "wig_eligible": False,
                "keywords": ["здоровье", "спорт", "сон", "питание", "харада", "разминка", "энергия", "рефлексия"],
            },
            "family_network": {
                "name": "Семья и окружение",
                "wig_eligible": False,
                "keywords": ["семья", "дети", "отношения", "друзья", "близкие", "наставничество"],
            },
        },
        "finance_targets": {
            "currency": "RUB",
            "reserve_target_min": 300000.0,
            "reserve_target_max": 500000.0,
            "planned_fixed_monthly_income": 0.0,
            "planned_monthly_reserve_contribution": 30000.0,
            "unplanned_spend_guard_rub": 5000.0,
            "reconcile_window_days": 5,
        },
        "receipt_policy": {
            "reconcile_window_days": 5,
            "auto_merge_tolerance_pct": 5.0,
            "confirm_tolerance_pct": 15.0,
            "priority_order": ["receipt_verified", "bank_statement", "voice_provisional", "task_hint"],
            "dedup_same_day_exact": True,
        },
        "calibration": {
            "auto_calibrated_wip": pr["max_daily_mit"],
            "daily_routine_patterns": [
                "wildberries", "ozon", "пункт выдачи", "выкупить", "помыть",
                "стрижка", "парикмахер", "магазин", "продукты", "уборка", "заправить",
            ],
            "logistics_keywords": [
                "wildberries", "ozon", "сдэк", "пункт выдачи", "выкупить",
                "забрать", "заправка", "почта", "магазин", "аптека",
            ],
            "non_person_wikilinks": [
                "проект", "финансы", "цели", "дневник", "система", "дом",
                "машина", "работа", "здоровье", "обучение", "шаблон", "стандарт",
            ],
            "extra_logistics_keywords": [],
            "system_wikilinks_exclude": [],
            "extra_stop_words": [],
            "wig_keywords": [],
            "known_people_stems": [],
            "domain_extra_keywords": {},
            "ignore_domain_phrases": [],
            "delegation_hints": {
                "house": "Тяжелый этап работ — рассмотреть помощь близких или подрядчиков.",
                "auto": "Специалист по авто — делегировать диагностику и замену."
            },
        },
        "pii_lint_guard_tokens": [],
        "ai_provider": {
            "provider": "gemini",
            "model": "gemini-3.8-flash",
            "fallback_models": ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite"],
            "base_url": "",
            "timeout_sec": 120,
            "temperature": 0.2,
            "privacy_mode": "mask",
        },
        "kaizen_limits": {
            "max_mit_per_day": pr["max_daily_mit"],
            "max_open_tasks_per_day": 7,
            "max_defer_count_before_5_why": 3,
        },
        "verification": {
            "ahp_cr_threshold": 0.10,
            "require_exact_citation_for_facts": True,
            "min_independent_clusters_for_high_risk": 2,
        },
        "privacy": {
            "block_class_a_external_send": True,
        },
        "agents_contract": [
            {"id": "engineer", "role": "Инженер Ядра", "mode": "0-token + PAL"},
            {"id": "strategist", "role": "Стратег и Гант", "mode": "Backcasting + 4DX + WOOP"},
            {"id": "financier", "role": "Финансист", "mode": "Markdown-First SSOT + Cashflow"},
            {"id": "lawyer", "role": "Юрист", "mode": "Critical Audit v4.0"},
            {"id": "marketer", "role": "Маркетинг и Продукт", "mode": "Innovation Accounting L1/L2"},
        ],
    }


def ensure_template_profile(handoff_dir: Optional[Path] = None) -> Path:
    ho = handoff_dir or HANDOFF_DIR
    ho.mkdir(parents=True, exist_ok=True)
    tpl_path = ho / "product_core_profile.template.json"
    atomic_write_text(tpl_path, json.dumps(build_universal_template_profile("entrepreneur"), ensure_ascii=False, indent=2) + "\n")
    return tpl_path


def load_core_profile(profile_path: Optional[Path] = None) -> dict[str, Any]:
    target = profile_path or ACTIVE_PROFILE_PATH
    if target.exists():
        try:
            return json.loads(target.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
    return build_universal_template_profile("entrepreneur")


def save_core_profile(profile: dict[str, Any], profile_path: Optional[Path] = None) -> Path:
    target = profile_path or ACTIVE_PROFILE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, json.dumps(profile, ensure_ascii=False, indent=2) + "\n")
    return target


def init_empty_vault_skeleton(
    vault_root: Path,
    ref_day: Optional[date] = None,
    profile: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    today = ref_day or date.today()
    prof = profile or build_universal_template_profile("entrepreneur")
    vs = prof.get("vault_structure") or {}

    daily_dir = vault_root / vs.get("daily_dir", "Дневник")
    goals_dir = vault_root / vs.get("goals_dir", "Цели")
    fin_dir = vault_root / vs.get("finance_dir", "Финансы")
    harada_dir = vault_root / vs.get("harada_dir", "Харада")
    tpl_dir = vault_root / vs.get("templates_dir", "Шаблоны")

    for d in (daily_dir, goals_dir, fin_dir, harada_dir, tpl_dir):
        d.mkdir(parents=True, exist_ok=True)

    d_str = today.strftime("%d.%m.%Y")
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    week_name = f"неделя с {mon.strftime('%d.%m.%Y')} по {sun.strftime('%d.%m.%Y')}"
    cur_month_name = f"План на {MONTHS_RU[today.month]} {today.year}"
    cur_year_name = f"План на {today.year} год"

    nm_y, nm_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    next_month_name = f"План на {MONTHS_RU[nm_m]} {nm_y}"
    next_year_name = f"План на {nm_y} год"

    created: list[str] = []

    def _create(path: Path, content: str) -> None:
        if not path.exists():
            atomic_write_text(path, content.strip() + "\n")
            created.append(str(path.relative_to(vault_root)))

    _create(goals_dir / "Цели на 90 лет.md", "# Цели на 90 лет\n- Сохранять здоровье, энергию и ясность мышления.\n- Оставить устойчивый продукт и сильную семью.")
    _create(goals_dir / "Цели на 70 лет.md", "🧭 [[Цели на 90 лет]]\n\n# Цели на 70 лет\n- Финансовая независимость и капитал.\n- Крепкое здоровье и активный образ жизни.")
    _create(goals_dir / "Цели на 55 лет.md", "🧭 [[Цели на 90 лет]] -> [[Цели на 70 лет]]\n\n# Цели на 55 лет\n- Запустить собственный системный продукт.\n- Сформировать финансовый резерв и устойчивый ритм жизни.")

    def _year_body(yr: int) -> str:
        return (
            f"🧭 [[Цели на 90 лет]] -> [[Цели на 70 лет]] -> [[Цели на 55 лет]]\n\n"
            f"# Стратегический план на {yr} год\n\n## Главные рычаги (WIG)\n"
            f"- [ ] Q1 {yr}: запустить базовый продукт и провести пилот на первых пользователях.\n"
            f"- [ ] Q1-Q2 {yr}: сформировать финансовый резерв 300 тыс. руб. и вести учет в [[Финансы]].\n"
            f"- [ ] Постоянно: дисциплина дня (Харада, целевой DEI 75-90%)."
        )

    _create(goals_dir / f"{cur_year_name}.md", _year_body(today.year))
    if nm_y != today.year:
        _create(goals_dir / f"{next_year_name}.md", _year_body(nm_y))

    _create(
        goals_dir / f"{cur_month_name}.md",
        f"🧭 [[Цели на 55 лет]] -> [[{cur_year_name}]]\n\n## 📌 Задачи месяца\n"
        f"- [ ] Проект: собрать минимальную рабочую версию базового продукта.\n"
        f"- [ ] Финансы: зафиксировать бюджет месяца и норму пополнения резерва.\n\n[[{week_name}]]",
    )
    _create(
        goals_dir / f"{next_month_name}.md",
        f"🧭 [[Цели на 55 лет]] -> [[{next_year_name}]]\n\n## 📌 Задачи месяца\n"
        f"- [ ] Проект: подготовить пилот базового продукта на первых пользователях.\n",
    )
    _create(
        goals_dir / f"{week_name}.md",
        f"[[{cur_month_name}]]\n\n[[{d_str}]]\n"
        f"- [ ] Проект: завершить первый модуль базового продукта\n\n"
        f"## 📋 Задачи недели\n- [ ] Финансы: сверить ежемесячные расходы и остаток резерва",
    )
    _create(
        daily_dir / f"{d_str}.md",
        f"# {d_str}\n\n"
        f"🧭 [[Цели на 90 лет]] -> [[Цели на 70 лет]] -> [[Цели на 55 лет]] -> [[{cur_year_name}]] -> [[{cur_month_name}]] -> [[{week_name}]]\n\n"
        f"## Приоритетные задачи дня\n"
        f"- [ ] Проект: завершить первый модуль базового продукта\n"
        f"- [ ] Оплатить хостинг 1 500 руб.\n"
        f"- [ ] Забрать выкупленную посылку (на 4 000 руб. для коллег и на 1 200 руб. себе)\n"
        f"- [x] Утренний запуск и планирование дня",
    )
    _create(
        harada_dir / f"{d_str} - Харада.md",
        f"# Квадрат Харады ({d_str})\n"
        f"- [x] **Утренний запуск** | Планирование дня\n"
        f"- [ ] **Фокус-слот (90 мин)** | Главный WIG\n"
        f"- [ ] **Отбой до 22:30** | Восстановление",
    )
    _create(
        fin_dir / "Ежемесячный контроль движения средств.md",
        f"# Ежемесячный контроль движения средств\n\n"
        f"## {MONTHS_RU[today.month].capitalize()} {today.year}\n"
        f"- Доход: +100 000 руб.\n- Расходы: -40 000 руб.",
    )
    _create(
        tpl_dir / "harada-obsidian-tracker.md",
        "```dataviewjs\n"
        "const page = dv.current();\n"
        "const weekName = 'неделя';\n"
        "// V71_CASCADE_DVJS\n"
        "dv.paragraph('🧭 [[Цели на 90 лет]] -> [[Цели на 70 лет]] -> [[Цели на 55 лет]]');\n"
        "```\n",
    )

    return {
        "vault_root": str(vault_root),
        "created_count": len(created),
        "created_files": created,
        "dirs": {
            "daily_dir": daily_dir,
            "goals_dir": goals_dir,
            "finance_dir": fin_dir,
            "harada_dir": harada_dir,
            "templates_dir": tpl_dir,
        },
    }
# V80_UNIFIED_PRODUCT_PROFILE: единая точка чтения (template v8.0 <- config/profile_core.json <- product_core_profile.json)
CORE_POLICY_PATH = BASE_DIR / "config" / "profile_core.json"


def _deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def load_unified_product_profile(
    profile_path: Optional[Path] = None,
    core_policy_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Собирает единый профиль в памяти без изменения личного JSON на диске."""
    merged = build_universal_template_profile("entrepreneur")
    pol_p = core_policy_path or CORE_POLICY_PATH
    if pol_p.exists():
        try:
            pol_data = json.loads(pol_p.read_text(encoding="utf-8-sig"))
            if isinstance(pol_data, dict):
                for sec in ("kaizen_limits", "verification", "privacy"):
                    if isinstance(pol_data.get(sec), dict):
                        merged[sec] = _deep_merge_dict(merged.get(sec) or {}, pol_data[sec])
        except Exception:
            pass

    target = profile_path or ACTIVE_PROFILE_PATH
    if target.exists():
        try:
            user_data = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(user_data, dict):
                merged = _deep_merge_dict(merged, user_data)
        except Exception:
            pass
    return merged

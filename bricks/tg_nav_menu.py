from __future__ import annotations

import json
import re
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.active_director_v4 import clean_for_telegram
from lego_core import (
    Config,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    ensure_clickable_dates_in_md,
    load_config,
    log,
)

# ==============================================================================
# TG_NAV_MENU v4.1 (Кубик LEGO #26 - Чистое динамическое меню Obsidian Vault)
# 1) Главный экран (7 сфер): Машина, Финансы, Бизнес, Право, Мой дом, Цели, Система
#    (удалена лишняя кнопка «Связи»)
# 2) «🎯 Цели»: строгая иерархия от малых интервалов к крупным (На контроле ->
#    Задачи дня -> План недели -> План месяца -> План на год -> Цели на 55 лет);
#    удалены избыточные кнопки «Ответ / Закрыть цель» и «Закрыть день»
# 3) «🏛 Бизнес»: Архитектор, ПЗГО, Новые проекты, Новые идеи, Архивные проекты
#    (удалена «Юридическая чистота»), динамические кнопки 3-го уровня и ниже,
#    жизненный цикл (создание, перевод в проекты, перенос в архив с обновлением кнопок)
# 4) Истинная кнопка «⬅️ Назад» возвращает строго на 1 уровень выше
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
BACKUP_DIR = BASE_DIR / "backups"
BIZ_CTX_DIR = HANDOFF_DIR / "biz_contexts"
NAV_STATE_PATH = HANDOFF_DIR / "tg_nav_menu_state.json"
LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
PENDING_TTL_SEC = 300
P = chr(124)

BACK_BUTTON = "⬅️ Назад"
HOME_BUTTON_LEGACY_1 = "⬅️ Назад (Главное меню)"
HOME_BUTTON_LEGACY_2 = "🏠 Главное меню"
BACK_TO_BIZ_LEGACY = "⬅️ К разделу Бизнес"
BACK_TO_LAW_LEGACY = "⬅️ К разделу Право"
CANCEL_BUTTON = "❌ Отмена"

FOLDER_BTN_PREFIX = "📁 "
NOTE_BTN_PREFIX = "📄 "

BTN_NEW_IDEA = "➕ Новая идея"
BTN_NEW_PROJECT = "➕ Новый проект"
BTN_NEW_SUBFOLDER = "➕ Подкаталог"
BTN_PROMOTE_PROJECT = "🚀 В Новые проекты"
BTN_MOVE_ARCHIVE = "🗄️ Перенести в архив"

MAIN_CATEGORIES = [
    ["🚗 Машина", "💰 Финансы"],
    ["🏛 Бизнес", "⚖️ Право"],
    ["🏠 Мой дом", "🎯 Цели"],
    ["⚙️ Система"],
]

STATIC_PARENTS: dict[str, str] = {
    "main": "main",
    "car": "main",
    "fin": "main",
    "biz": "main",
    "law": "main",
    "house": "main",
    "goals": "main",
    "sys": "main",
    "biz_arch": "biz",
    "biz_pzgo": "biz",
}

DIR_ROOT_PARENTS: dict[str, str] = {
    "Бизнес/Новые проекты": "biz",
    "Бизнес/Новые идеи": "biz",
    "Бизнес/Архивные проекты": "biz",
    "Право/Мои дела": "law",
    "Право/Дела других": "law",
}

CATEGORY_KEYBOARDS: dict[str, dict[str, Any]] = {
    "main": {
        "title": "📱 Главное меню (7 сфер Obsidian Vault)\nВыберите сферу или продиктуйте голосовое:",
        "placeholder": "Выберите сферу Obsidian или диктуйте",
        "rows": MAIN_CATEGORIES,
    },
    "car": {
        "title": "🚗 Машина (машин.md / Требуется сделать в машине.md / Бенз.md):",
        "placeholder": "Бенз, состояние, план работ, сделано, аналитика",
        "rows": [
            ["⛽ Бенз", "🔎 Состояние машины"],
            ["🔧 Что требуется сделать", "✅ Что сделано"],
            ["📊 Аналитика авто", BACK_BUTTON],
        ],
    },
    "fin": {
        "title": "💰 Финансы (Финансовый учет / Ежемесячный контроль / долг / ФССП):",
        "placeholder": "Доходы, долги, ФССП, анализ по периодам",
        "rows": [
            ["💼 Активный доход", "🛡️ Пассивный доход"],
            ["📑 Долговые обязательства", "⚖️ Данные ФССП"],
            ["📅 Финансы: День", "📆 Финансы: Неделя"],
            ["🗓️ Финансы: Месяц", "📊 Финансы: Год"],
            ["🧾 Чеки / Выписка", "⚖️ Сверка (HITL)"],
            [BACK_BUTTON],
        ],
    },
    "biz": {
        "title": "🏛 Бизнес - выберите направление:",
        "placeholder": "Архитектор, ПЗГО, новые проекты, идеи, архив",
        "rows": [
            ["🏛 Архитектор", "🏭 ПЗГО"],
            ["🚀 Новые проекты", "💡 Новые идеи"],
            ["🗄️ Архивные проекты", BACK_BUTTON],
        ],
    },
    "biz_arch": {
        "title": "🏛 Бизнес -> Архитектор (советник бизнесмена, юриста и мудреца):",
        "placeholder": "Цель, юнит-экономика, воронка, диагностика, риски",
        "rows": [
            ["📊 Состояние Архитектора", "🎯 Фин. цель и налоги"],
            ["📐 Юнит-экономика", "🔄 Воронка и клиенты"],
            ["🧭 Диагностика (10 блоков)", "⚠️ Разбор отклонений"],
            ["📝 Заметка Архитектор", BACK_BUTTON],
        ],
    },
    "biz_pzgo": {
        "title": "🏭 Бизнес -> ПЗГО (ПЗГО.md - оперативное управление и контроль):",
        "placeholder": "Сводка, задачи, персонал и последние записи ПЗГО",
        "rows": [
            ["📋 Сводка ПЗГО", "📌 Задачи ПЗГО"],
            ["👥 Персонал и смены ПЗГО", "📝 Последние записи ПЗГО"],
            [BACK_BUTTON],
        ],
    },
    "law": {
        "title": "⚖️ Право (папка Право\\ -> Мои дела / Дела других):",
        "placeholder": "Мои дела, Дела других, ФССП, проверка документа",
        "rows": [
            ["📂 Мои дела", "👥 Дела других"],
            ["⚖️ Реестр ФССП", "📜 Проверка договора/иска"],
            [BACK_BUTTON],
        ],
    },
    "house": {
        "title": "🏠 Мой дом (Мой дом.md / папка Тарасково\\ - цель 01.08.2029):",
        "placeholder": "Гант дома, заметки Тарасково, режим погоды",
        "rows": [
            ["📐 Гант строительства", "📝 Заметки Тарасково"],
            ["❄️ Режим Мороз", "🌨 Режим Зима"],
            ["☀️ Режим Тепло", BACK_BUTTON],
        ],
    },
    "goals": {
        "title": "🎯 Цели (иерархия: На контроле -> День -> Неделя -> Месяц -> Год -> 55 лет):",
        "placeholder": "На контроле, день, неделя, месяц, год, 55 лет",
        "rows": [
            ["📋 На контроле", "📅 Задачи дня"],
            ["📆 План недели", "🗓️ План месяца"],
            ["📅 План на год (2027)", "🎯 Цели на 55 лет"],
            [BACK_BUTTON],
        ],
    },
    "sys": {
        "title": "⚙️ Система и Быт (Савчука.md / Аудит / 26 кубиков):",
        "placeholder": "Счетчики, аудит, статус модулей, квоты",
        "rows": [
            ["💡 Счётчики (Савчука)", "🛡️ Аудит Плана 2027"],
            ["⚙️ Статус 26 кубиков", "🔋 Квоты API"],
            ["❓ Справка", BACK_BUTTON],
        ],
    },
}

BUTTON_TO_CMD: dict[str, str] = {
    BACK_BUTTON: "/menu back",
    HOME_BUTTON_LEGACY_1: "/menu back",
    HOME_BUTTON_LEGACY_2: "/menu main",
    BACK_TO_BIZ_LEGACY: "/menu biz",
    BACK_TO_LAW_LEGACY: "/menu law",
    CANCEL_BUTTON: "/menu cancel",
    "🚗 Машина": "/menu car",
    "💰 Финансы": "/menu fin",
    "🏛 Бизнес": "/menu biz",
    "🏛 Бизнес (Архитектор)": "/menu biz",
    "⚖️ Право": "/menu law",
    "🏠 Мой дом": "/menu house",
    "🎯 Цели": "/menu goals",
    "📓 Дневник и Цели": "/menu goals",
    "⚙️ Система": "/menu sys",
    "⛽ Бенз": "/fuel",
    "🔎 Состояние машины": "/car",
    "🔧 Что требуется сделать": "/obs_view car_todo",
    "✅ Что сделано": "/obs_view car_done",
    "📊 Аналитика авто": "/obs_view car_analytics",
    "💼 Активный доход": "/obs_view fin_active",
    "🛡️ Пассивный доход": "/obs_view fin_passive",
    "📑 Долговые обязательства": "/debt",
    "⚖️ Данные ФССП": "/fssp",
    "📅 Финансы: День": "/obs_view fin_day",
    "📆 Финансы: Неделя": "/obs_view fin_week",
    "🗓️ Финансы: Месяц": "/obs_view fin_month",
    "📊 Финансы: Год": "/obs_view fin_year",
    "📊 Итоги года": "/obs_view fin_year",
    "🏛 Архитектор": "/menu biz_arch",
    "🏭 ПЗГО": "/menu biz_pzgo",
    "🚀 Новые проекты": "/menu dir:Бизнес/Новые проекты",
    "📂 Все проекты / Новый бизнес": "/menu dir:Бизнес/Новые проекты",
    "💡 Новые идеи": "/menu dir:Бизнес/Новые идеи",
    "🗄️ Архивные проекты": "/menu dir:Бизнес/Архивные проекты",
    "🗄️ Архивные дела": "/menu dir:Бизнес/Архивные проекты",
    BTN_NEW_IDEA: "/menu ask new_idea",
    BTN_NEW_PROJECT: "/menu ask new_project",
    BTN_NEW_SUBFOLDER: "/menu ask new_subfolder",
    BTN_PROMOTE_PROJECT: "/menu promote_cur",
    BTN_MOVE_ARCHIVE: "/menu archive_cur",
    "📊 Состояние Архитектора": "/biz status",
    "📊 Состояние бизнеса": "/biz status",
    "🎯 Фин. цель и налоги": "/menu ask biz_goal",
    "📐 Юнит-экономика": "/menu ask biz_unit",
    "🔄 Воронка и клиенты": "/menu ask biz_funnel",
    "🧭 Диагностика (10 блоков)": "/menu ask biz_router",
    "⚠️ Разбор отклонений": "/menu ask biz_diha",
    "📝 Заметка Архитектор": "/obs_view arch_note",
    "📋 Сводка ПЗГО": "/obs_view pzgo_summary",
    "📌 Задачи ПЗГО": "/obs_view pzgo_tasks",
    "👥 Персонал и смены ПЗГО": "/obs_view pzgo_staff",
    "📝 Последние записи ПЗГО": "/obs_view pzgo_recent",
    "📂 Мои дела": "/menu dir:Право/Мои дела",
    "👥 Дела других": "/menu dir:Право/Дела других",
    "⚖️ Реестр ФССП": "/fssp",
    "📜 Проверка договора/иска": "/menu ask audit_b",
    "📐 Гант строительства": "/house",
    "📝 Заметки Тарасково": "/obs_view house_notes",
    "❄️ Режим Мороз": "/house_mode мороз",
    "🌨 Режим Зима": "/house_mode зима",
    "☀️ Режим Тепло": "/house_mode тепло",
    "📋 На контроле": "/control",
    "📅 Задачи дня": "/obs_view plan_day",
    "📆 План недели": "/obs_view plan_week",
    "🗓️ План месяца": "/obs_view plan_month",
    "📅 План на год (2027)": "/obs_view plan_year",
    "🎯 Цели на 55 лет": "/obs_view goals_55",
    "💡 Счётчики (Савчука)": "/sav",
    "🛡️ Аудит Плана 2027": "/audit_b План на 2027 год",
    "⚙️ Статус 26 кубиков": "/status",
    "🔋 Квоты API": "/quota",
    "❓ Справка": "/help",
}

ASK_SPECS: dict[str, dict[str, str]] = {
    "new_idea": {
        "cmd_prefix": "/menu create_idea",
        "prompt": "💡 Напишите название новой идеи (можно через дефис добавить краткую суть, например: Академия развития - обучение мышлению и коммуникациям):",
    },
    "new_project": {
        "cmd_prefix": "/menu create_project",
        "prompt": "🚀 Напишите название нового проекта в изучении (можно через дефис добавить описание):",
    },
    "new_subfolder": {
        "cmd_prefix": "/menu create_sub",
        "prompt": "📁 Напишите название нового подкаталога внутри текущего проекта/идеи:",
    },
    "biz_router": {
        "cmd_prefix": "/biz router",
        "prompt": "🧭 Опишите бизнес или идею (ниша, чек, стадия, главная проблема) - проведу диагностику по 10 блокам с бизнес- и правовым разбором:",
    },
    "biz_goal": {
        "cmd_prefix": "/biz goal",
        "prompt": "🎯 Напишите цель по доходу, налоговый режим, резерв и рентабельность (например: 500 000 руб./мес. чистыми, УСН 6%, резерв 20%, ROS 40%):",
    },
    "biz_unit": {
        "cmd_prefix": "/biz unit",
        "prompt": "📐 Напишите вводные расчёта сделки (средний чек, себестоимость, стоимость привлечения клиента, постоянные расходы в месяц):",
    },
    "biz_funnel": {
        "cmd_prefix": "/biz funnel",
        "prompt": "🔄 Напишите параметры воронки (каналы, конверсии, чек, сколько клиентов в месяц тянете по ресурсу времени):",
    },
    "biz_diha": {
        "cmd_prefix": "/biz diha",
        "prompt": "⚠️ Опишите отклонение или проблемную ситуацию (план vs факт) - дам разбор причин, правовые риски и план действий:",
    },
    "audit_b": {
        "cmd_prefix": "/audit_b",
        "prompt": "📜 Напишите название заметки в Obsidian (например: План на 2027 год) или вставьте текст договора/документа для критической проверки:",
    },
}


def _alt(words: list[str]) -> str:
    return "(?:" + P.join(words) + ")"


HANDS_FREE_PREFIX_RULES: tuple[tuple[str, str], ...] = (
    (r"^" + _alt([r"перенес\w*\s+в\s+архив", r"в\s+архив\s+проект", r"архивир\w*\s+проект", r"закр\w*\s+проект\s+в\s+архив"]) + r"\b[\s,:;\-]*", "/menu archive_named"),
    (r"^проект\s+([^\r\n,.;]+?)\s+нереализуем[^\r\n]*$", "/menu archive_named_full"),
    (r"^" + _alt([r"новая\s+идея", r"добавь\s+идею", r"создай\s+идею"]) + r"\b[\s,:;\-]*", "/menu create_idea"),
    (r"^" + _alt([r"новый\s+проект", r"добавь\s+проект", r"создай\s+проект"]) + r"\b[\s,:;\-]*", "/menu create_project"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+" + _alt(["цель", "цели", "доход"]) + r"\b[\s,:;\-]*", "/biz goal"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+" + _alt(["юнит", "экономика", "маржа", "сделка"]) + r"\b[\s,:;\-]*", "/biz unit"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+" + _alt(["диагностика", "роутер", "разбор"]) + r"\b[\s,:;\-]*", "/biz router"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+" + _alt(["воронка", "лиды", "клиенты"]) + r"\b[\s,:;\-]*", "/biz funnel"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+" + _alt(["риск", "риски", "отклонение", "диха", "diha"]) + r"\b[\s,:;\-]*", "/biz diha"),
    (r"^" + _alt(["бизнес", "архитектор"]) + r"\s+статус\b[\s,:;\-]*$", "/biz status"),
)


def _escape_tg_mentions(text: str) -> str:
    return re.sub(r"@([A-Za-z0-9_]{3,})", "@\u200b\\1", text or "")


def _clean_folder_name(raw: str) -> str:
    s = re.sub(r'[<>:"/\\?*]+', " ", (raw or "").strip())
    s = re.sub(r"\s{2,}", " ", s).strip(" .")
    return s[:64]


def _get_vault_root_safe() -> Optional[Path]:
    try:
        cfg = load_config()
        vr = getattr(cfg, "vault_root", None)
        if vr:
            return Path(vr)
    except Exception:
        pass
    return None


def _norm_rel_dir(rel_str: str) -> str:
    parts = [p.strip() for p in (rel_str or "").replace("\\", "/").split("/") if p.strip() and p.strip() not in (".", "..")]
    return "/".join(parts)


def _parent_of_node(node: str) -> str:
    n = (node or "main").strip()
    if n in STATIC_PARENTS:
        return STATIC_PARENTS[n]
    if n.startswith("dir:"):
        rel = _norm_rel_dir(n[4:])
        if rel in DIR_ROOT_PARENTS:
            return DIR_ROOT_PARENTS[rel]
        if "/" in rel:
            parent_rel = rel.rsplit("/", 1)[0]
            if parent_rel in ("Бизнес",):
                return "biz"
            if parent_rel in ("Право",):
                return "law"
            return f"dir:{parent_rel}"
    return "main"


def _resolve_safe_vault_dir(rel_str: str) -> Optional[Path]:
    vr = _get_vault_root_safe()
    if not vr:
        return None
    rel = _norm_rel_dir(rel_str)
    if not rel:
        return None
    cand = (vr / Path(*rel.split("/"))).resolve()
    try:
        cand.relative_to(vr.resolve())
    except ValueError:
        return None
    return cand


def _list_dir_entries(rel_str: str) -> tuple[list[Path], list[Path]]:
    target = _resolve_safe_vault_dir(rel_str)
    if not target or not target.exists() or not target.is_dir():
        return [], []
    subdirs = [d for d in sorted(target.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    notes = [f for f in sorted(target.glob("*.md")) if not f.name.startswith(".")]
    return subdirs, notes


def _build_dynamic_dir_view_and_keyboard(rel_str: str) -> tuple[str, dict[str, Any]]:
    rel = _norm_rel_dir(rel_str)
    subdirs, notes = _list_dir_entries(rel)
    parts = rel.split("/")
    title_path = " -> ".join(_escape_tg_mentions(p) for p in parts)

    is_ideas_root = (rel == "Бизнес/Новые идеи")
    is_projects_root = (rel == "Бизнес/Новые проекты")
    is_archive_root = (rel == "Бизнес/Архивные проекты")
    in_ideas_child = rel.startswith("Бизнес/Новые идеи/")
    in_projects_child = rel.startswith("Бизнес/Новые проекты/")
    in_archive_child = rel.startswith("Бизнес/Архивные проекты/")

    if is_ideas_root:
        icon = "💡"
    elif is_projects_root:
        icon = "🚀"
    elif is_archive_root or in_archive_child:
        icon = "🗄️"
    elif rel.startswith("Право/"):
        icon = "⚖️"
    else:
        icon = "📁"

    lines = [f"{icon} {title_path}"]
    if subdirs:
        lines.append(f"• Подкаталоги ({len(subdirs)}): " + ", ".join(_escape_tg_mentions(d.name) for d in subdirs[:12]))
    if notes:
        lines.append(f"• Заметки ({len(notes)}): " + ", ".join(_escape_tg_mentions(f.stem) for f in notes[:10]))
    if not subdirs and not notes:
        lines.append("• Раздел пока пуст.")

    rows: list[list[str]] = []
    cur_r: list[str] = []
    for d in subdirs[:12]:
        lbl = f"{FOLDER_BTN_PREFIX}{d.name[:52]}"
        if len(d.name) > 20:
            if cur_r:
                rows.append(cur_r)
                cur_r = []
            rows.append([lbl])
        else:
            cur_r.append(lbl)
            if len(cur_r) == 2:
                rows.append(cur_r)
                cur_r = []
    if cur_r:
        rows.append(cur_r)

    note_r: list[str] = []
    for nf in notes[:6]:
        lbl_n = f"{NOTE_BTN_PREFIX}{nf.stem[:52]}"
        if len(nf.stem) > 20:
            if note_r:
                rows.append(note_r)
                note_r = []
            rows.append([lbl_n])
        else:
            note_r.append(lbl_n)
            if len(note_r) == 2:
                rows.append(note_r)
                note_r = []
    if note_r:
        rows.append(note_r)

    if is_ideas_root:
        rows.append([BTN_NEW_IDEA, BACK_BUTTON])
    elif is_projects_root:
        rows.append([BTN_NEW_PROJECT, BACK_BUTTON])
    elif in_ideas_child:
        rows.append([BTN_NEW_SUBFOLDER, BTN_PROMOTE_PROJECT])
        rows.append([BTN_MOVE_ARCHIVE, BACK_BUTTON])
    elif in_projects_child:
        rows.append([BTN_NEW_SUBFOLDER, BTN_MOVE_ARCHIVE])
        rows.append([BACK_BUTTON])
    else:
        rows.append([BACK_BUTTON])

    kb = {
        "keyboard": [[{"text": lbl} for lbl in r] for r in rows],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": _escape_tg_mentions(parts[-1])[:64],
    }
    return "\n".join(lines), kb


def build_reply_keyboard(category: str = "main", include_cancel_only: bool = False) -> dict[str, Any]:
    if include_cancel_only:
        return {
            "keyboard": [[{"text": CANCEL_BUTTON}, {"text": BACK_BUTTON}]],
            "resize_keyboard": True,
            "is_persistent": True,
            "input_field_placeholder": "Введите или продиктуйте данные...",
        }
    if category.startswith("dir:"):
        _, kb = _build_dynamic_dir_view_and_keyboard(category[4:])
        return kb
    eff_cat = "goals" if category == "diary" else category
    spec = CATEGORY_KEYBOARDS.get(eff_cat, CATEGORY_KEYBOARDS["main"])
    rows = [list(r) for r in spec["rows"]]
    placeholder = str(spec.get("placeholder") or "Выберите раздел")[:64]
    return {
        "keyboard": [[{"text": label} for label in row] for row in rows],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": placeholder[:64],
    }


def load_nav_state() -> dict[str, Any]:
    if not NAV_STATE_PATH.exists():
        return {"category": "main", "pending": None}
    try:
        d = json.loads(NAV_STATE_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {"category": "main", "pending": None}


def save_nav_state(state: dict[str, Any]) -> None:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(NAV_STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def set_pending_action(ask_key: str) -> None:
    st = load_nav_state()
    st["pending"] = {
        "ask_key": ask_key,
        "cmd_prefix": ASK_SPECS[ask_key]["cmd_prefix"],
        "ts": time.time(),
    }
    save_nav_state(st)


def clear_pending_action() -> None:
    st = load_nav_state()
    if st.get("pending") is not None:
        st["pending"] = None
        save_nav_state(st)


def consume_pending_action() -> Optional[dict[str, Any]]:
    st = load_nav_state()
    pend = st.get("pending")
    if not isinstance(pend, dict):
        return None
    ts = float(pend.get("ts") or 0.0)
    st["pending"] = None
    save_nav_state(st)
    if (time.time() - ts) > PENDING_TTL_SEC:
        return None
    return pend


def _extract_rhythm_cmd_arg_v74(raw_text: str) -> Optional[str]:
    st = (raw_text or "").strip()
    low = st.lower()
    if low in ("рабочий ритм", "/ритм", "/rhythm", "/смена", "/shift"):
        return ""
    for pref in ("/смена ", "/shift ", "/ритм ", "/rhythm "):
        if low.startswith(pref):
            return st[len(pref):].strip().replace(" ", "")
    return None


def is_nav_or_command_text(raw_text: str) -> bool:
    txt = (raw_text or "").strip()
    if not txt:
        return False
    low = txt.lower()
    if txt in BUTTON_TO_CMD or txt.startswith(FOLDER_BTN_PREFIX) or txt.startswith(NOTE_BTN_PREFIX):
        return True
    if txt.startswith("/"):
        return True
    if "fn=" in low and "s=" in low and "t=" in low:
        return True
    if _extract_rhythm_cmd_arg_v74(txt) is not None:
        return True
    if low in ("💳 финансы ↔ задачи", "рабочий ритм"):
        return True
    st = load_nav_state()
    pend = st.get("pending")
    if isinstance(pend, dict):
        ts = float(pend.get("ts") or 0.0)
        if pend.get("cmd_prefix") and (time.time() - ts) <= PENDING_TTL_SEC:
            return True
    for pat, _ in HANDS_FREE_PREFIX_RULES:
        if re.match(pat, low, flags=re.IGNORECASE):
            return True
    return False


# NAV_MENU_DOUBLE_SAFE_V21: идемпотентный перевод кнопок и pending-ввода (защита от двойного вызова)
def translate_incoming_text_to_command(raw_text: str) -> Optional[str]:
    txt = (raw_text or "").strip()
    if not txt:
        return None
    low = txt.lower()

    if low in ("/стена все", "/yoro all"):
        clear_pending_action()
        return "/obs_view yoro_all"
    if low in ("/стена", "/yoro"):
        clear_pending_action()
        return "/obs_view yoro_day"

    r_arg = _extract_rhythm_cmd_arg_v74(txt)
    if r_arg is not None:
        clear_pending_action()
        return f"/obs_view rhythm_view{P}{r_arg}" if r_arg else "/obs_view rhythm_view"

    if low in ("💳 финансы ↔ задачи", "/fin_tasks", "/финзадачи"):
        clear_pending_action()
        return "/obs_view fin_task_bridge"
    if low in ("/core_status", "/ядро"):
        clear_pending_action()
        return "/obs_view core_status"
    if low in ("/chrono", "/хронология"):
        clear_pending_action()
        return "/obs_view chrono_day"
    if txt == "🚀 План дня и Резервы" or low in ("/plan_opt", "/efficiency", "/резервы", "/эффективность"):
        clear_pending_action()
        return "/obs_view operator_efficiency"
    if txt == "🧭 Каскад целей" or low in ("/cascade", "/каскад"):
        clear_pending_action()
        return "/obs_view goal_cascade"
    if txt == "🔭 Цели 70 / 90 лет":
        clear_pending_action()
        return "/obs_view goals_70_90"

    if "fn=" in low and "s=" in low and "t=" in low:
        clear_pending_action()
        return f"/menu ingest_qr {txt}"

    mapped = BUTTON_TO_CMD.get(txt)
    if mapped:
        if not mapped.startswith("/menu ask "):
            clear_pending_action()
        return mapped

    if txt.startswith(FOLDER_BTN_PREFIX):
        clear_pending_action()
        fld = txt[len(FOLDER_BTN_PREFIX) :].strip()
        return f"/menu open_sub {fld}" if fld else "/menu back"

    if txt.startswith(NOTE_BTN_PREFIX):
        clear_pending_action()
        nt = txt[len(NOTE_BTN_PREFIX) :].strip()
        return f"/obs_view note_in_cur {nt}" if nt else "/menu back"

    if txt.startswith("/"):
        clear_pending_action()
        return None

    st_now = load_nav_state()
    last_c = st_now.get("last_consumed")
    if isinstance(last_c, dict):
        if last_c.get("text") == txt and (time.time() - float(last_c.get("ts") or 0.0)) < 15.0:
            return str(last_c.get("mapped") or "") or None

    pend = consume_pending_action()
    if pend and pend.get("cmd_prefix"):
        res_cmd = f"{pend['cmd_prefix']} {txt}"
        st_after = load_nav_state()
        st_after["last_consumed"] = {"text": txt, "mapped": res_cmd, "ts": time.time()}
        save_nav_state(st_after)
        return res_cmd

    for pat, cmd_prefix in HANDS_FREE_PREFIX_RULES:
        m = re.match(pat, low, flags=re.IGNORECASE)
        if m:
            if cmd_prefix == "/menu archive_named_full":
                proj = txt[m.start(1) : m.end(1)].strip()
                return f"/menu archive_named {proj}"
            rest = txt[m.end() :].strip()
            return f"{cmd_prefix} {rest}".strip()

    return None


def _create_structured_biz_entry(parent_rel: str, raw_input: str, kind_label: str) -> tuple[str, str]:
    text = (raw_input or "").strip()
    if not text:
        return "⚠️ Укажите название.", f"dir:{parent_rel}"
    parts = re.split(r"\s+[-–]\s+", text, maxsplit=1)
    name = _clean_folder_name(parts[0])
    desc = parts[1].strip() if len(parts) > 1 else ""
    if not name:
        return "⚠️ Некорректное название.", f"dir:{parent_rel}"

    parent_dir = _resolve_safe_vault_dir(parent_rel)
    if not parent_dir:
        return "⚠️ Не удалось определить путь в Obsidian.", "biz"
    parent_dir.mkdir(parents=True, exist_ok=True)
    new_dir = parent_dir / name
    new_dir.mkdir(parents=True, exist_ok=True)

    today_s = date.today().strftime("%d.%m.%Y")
    card_p = new_dir / f"{name}.md"
    if not card_p.exists():
        card_md = "\n".join([
            f"🧭 [[Бизнес]] -> [[{name}]]",
            "",
            f"# {name}",
            f"– статус: {kind_label} (создано [[{today_s}]])",
            f"– суть: {desc or 'в стадии проработки'}",
            "",
            "## Ключевые гипотезы и шаги",
            "- [ ] Определить целевую аудиторию и ценностное предложение",
            "- [ ] Проверить юнит-экономику и правовой контур",
            "",
        ])
        atomic_write_text(card_p, ensure_clickable_dates_in_md(card_md))

    new_rel = f"{_norm_rel_dir(parent_rel)}/{name}"
    return f"✅ Создано в «{parent_rel}»: {name}\nКнопка «📁 {name}» уже добавлена в меню.", f"dir:{new_rel}"


def _move_biz_folder(src_rel: str, dest_parent_rel: str, reason_note: str = "") -> tuple[str, str]:
    src_dir = _resolve_safe_vault_dir(src_rel)
    dest_parent = _resolve_safe_vault_dir(dest_parent_rel)
    if not src_dir or not src_dir.exists() or not src_dir.is_dir() or not dest_parent:
        return "⚠️ Исходная папка проекта не найдена.", "biz"

    proj_name = src_dir.name
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_parent / proj_name
    if dest_dir.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        dest_dir = dest_parent / f"{proj_name}_{stamp}"

    stamp_b = datetime.now().strftime("%Y%m%d_%H%M%S")
    bkp_p = BACKUP_DIR / f"biz_move_{stamp_b}" / proj_name
    bkp_p.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(src_dir), str(bkp_p), dirs_exist_ok=True)

    shutil.move(str(src_dir), str(dest_dir))

    card_p = dest_dir / f"{proj_name}.md"
    today_s = date.today().strftime("%d.%m.%Y")
    if card_p.exists():
        raw_c = card_p.read_text(encoding="utf-8-sig", errors="ignore").rstrip()
        note_line = f"\n\n– [[{today_s}]]: перенесено в `{dest_parent_rel}`" + (f" ({reason_note})" if reason_note else "") + "\n"
        atomic_write_text(card_p, ensure_clickable_dates_in_md(raw_c + note_line))

    if dest_parent_rel == "Бизнес/Архивные проекты" and BIZ_CTX_DIR.exists():
        slug_cand = re.sub(r"[^a-zа-яё0-9_\-]+", "_", proj_name.lower()).strip("_")
        ctx_f = BIZ_CTX_DIR / f"{slug_cand}.json"
        if ctx_f.exists():
            arch_ctx_dir = BIZ_CTX_DIR / "_archived"
            arch_ctx_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(ctx_f), str(arch_ctx_dir / ctx_f.name))

    return f"✅ «{proj_name}» перенесен в «{dest_parent_rel}». Кнопки меню обновлены автоматически.", f"dir:{dest_parent_rel}"


def _find_project_rel_by_name(query: str) -> Optional[str]:
    q = (query or "").strip().lower()
    if not q:
        return None
    for base_rel in ("Бизнес/Новые проекты", "Бизнес/Новые идеи"):
        subdirs, _ = _list_dir_entries(base_rel)
        for d in subdirs:
            if d.name.lower() == q:
                return f"{base_rel}/{d.name}"
        for d in subdirs:
            if q in d.name.lower() or d.name.lower().startswith(q):
                return f"{base_rel}/{d.name}"
    return None


def handle_menu_command(arg: str = "") -> tuple[str, dict[str, Any]]:
    raw_arg = (arg or "").strip()
    parts = raw_arg.split(maxsplit=1)
    sub = parts[0].lower() if parts else "main"
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "fin_intake":
        from bricks.finance_ssot_engine import get_ssot
        q_len = len(get_ssot(load_config()).load_hitl_queue())
        st = load_nav_state()
        st["category"] = "fin_intake"
        save_nav_state(st)
        msg = (
            "🧾 Каскадный прием чеков ФНС и CSV-выписок (SSOT v3.2)\n\n"
            "1. Отправьте фото чека (сначала локальный QR за 0 токенов; без QR - Vision).\n"
            "2. Или вставьте текст QR-кода (t=...&s=...&fn=...).\n"
            "3. Или прикрепите CSV-выписку банка (0 токенов).\n"
            "4. Добавить правило без правки кода: /menu add_rule расход Продукты вкусвилл\n\n"
            f"• Спорных сверок в очереди HITL: {q_len}"
        )
        return msg, build_reply_keyboard("fin")

    if sub == "fin_hitl":
        from bricks.finance_intake import render_next_hitl_card
        from bricks.finance_ssot_engine import get_ssot
        card_txt, hid = render_next_hitl_card(get_ssot(load_config()))
        st = load_nav_state()
        if hid:
            st["category"] = "fin_hitl"
            st["active_hitl_id"] = hid
            save_nav_state(st)
            return card_txt, build_reply_keyboard("fin_hitl")
        st["category"] = "fin"
        st["active_hitl_id"] = None
        save_nav_state(st)
        return card_txt, build_reply_keyboard("fin")

    if sub in ("hitl_replace", "hitl_keep", "hitl_drop"):
        from bricks.finance_intake import render_next_hitl_card
        from bricks.finance_ssot_engine import get_ssot
        ssot = get_ssot(load_config())
        st = load_nav_state()
        hid = rest or str(st.get("active_hitl_id") or "")
        if not hid:
            q = ssot.load_hitl_queue()
            hid = str(q[0]["hitl_id"]) if q else ""
        if not hid:
            st["category"] = "fin"
            save_nav_state(st)
            return "✅ Очередь сверки пуста.", build_reply_keyboard("fin")
        dec_map = {"hitl_replace": "replace", "hitl_keep": "keep_both", "hitl_drop": "drop"}
        res_s = ssot.resolve_hitl(hid, dec_map[sub], ref_today=date.today())
        next_txt, next_hid = render_next_hitl_card(ssot)
        if next_hid:
            st["category"] = "fin_hitl"
            st["active_hitl_id"] = next_hid
            save_nav_state(st)
            return f"✅ Выполнено ({res_s}).\n\n" + next_txt, build_reply_keyboard("fin_hitl")
        st["category"] = "fin"
        st["active_hitl_id"] = None
        save_nav_state(st)
        return f"✅ Выполнено ({res_s}).\n" + next_txt, build_reply_keyboard("fin")

    if sub == "ingest_qr" and rest:
        from bricks.finance_intake import ingest_fns_qr_text
        from bricks.finance_ssot_engine import get_ssot
        res, reply_txt = ingest_fns_qr_text(get_ssot(load_config()), rest, ref_today=date.today())
        if res.action == "queued_hitl" and res.hitl_item:
            st = load_nav_state()
            st["category"] = "fin_hitl"
            st["active_hitl_id"] = res.hitl_item.hitl_id
            save_nav_state(st)
            return reply_txt, build_reply_keyboard("fin_hitl")
        return reply_txt, build_reply_keyboard("fin")

    if sub == "add_rule" and rest:
        from bricks.finance_intake import learn_operator_rule
        from bricks.finance_ssot_engine import PROFILE_PATH
        toks = rest.split(maxsplit=2)
        if len(toks) < 3:
            return "⚠️ Формат: /menu add_rule расход Продукты вкусвилл", build_reply_keyboard("fin")
        d_arg = "in" if toks[0].lower() in ("доход", "in", "+") else "out"
        return learn_operator_rule(PROFILE_PATH, d_arg, toks[1], toks[2]), build_reply_keyboard("fin")

    st = load_nav_state()
    cur_cat = str(st.get("category") or "main")

    if sub == "diary":
        sub = "goals"

    if sub == "back":
        clear_pending_action()
        parent = _parent_of_node(cur_cat)
        st["category"] = parent
        save_nav_state(st)
        if parent.startswith("dir:"):
            return _build_dynamic_dir_view_and_keyboard(parent[4:])
        spec = CATEGORY_KEYBOARDS.get(parent, CATEGORY_KEYBOARDS["main"])
        return spec["title"], build_reply_keyboard(parent)

    if sub == "cancel":
        clear_pending_action()
        if cur_cat.startswith("dir:"):
            t, kb = _build_dynamic_dir_view_and_keyboard(cur_cat[4:])
            return "✅ Ввод отменен.\n" + t, kb
        eff = cur_cat if cur_cat in CATEGORY_KEYBOARDS else "main"
        return "✅ Ввод отменен. Выберите действие:", build_reply_keyboard(eff)

    if sub == "ask" and rest.lower() in ASK_SPECS:
        ask_key = rest.lower()
        set_pending_action(ask_key)
        return ASK_SPECS[ask_key]["prompt"], build_reply_keyboard(include_cancel_only=True)

    if sub == "open_sub" and rest:
        clear_pending_action()
        target_rel: Optional[str] = None
        if cur_cat.startswith("dir:"):
            cur_rel = _norm_rel_dir(cur_cat[4:])
            subdirs, _ = _list_dir_entries(cur_rel)
            low_r = rest.lower()
            for d in subdirs:
                if d.name.lower() == low_r or d.name.lower().startswith(low_r):
                    target_rel = f"{cur_rel}/{d.name}"
                    break
        if not target_rel:
            for root_r in DIR_ROOT_PARENTS.keys():
                subdirs, _ = _list_dir_entries(root_r)
                for d in subdirs:
                    if d.name.lower() == rest.lower() or d.name.lower().startswith(rest.lower()):
                        target_rel = f"{root_r}/{d.name}"
                        break
                if target_rel:
                    break
        if target_rel:
            new_node = f"dir:{target_rel}"
            st["category"] = new_node
            save_nav_state(st)
            return _build_dynamic_dir_view_and_keyboard(target_rel)
        return f"⚠️ Подкаталог «{_escape_tg_mentions(rest)}» не найден.", build_reply_keyboard(cur_cat)

    if sub == "create_idea":
        clear_pending_action()
        msg, new_node = _create_structured_biz_entry("Бизнес/Новые идеи", rest, "новая идея (на изучении)")
        st["category"] = new_node
        save_nav_state(st)
        t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:]) if new_node.startswith("dir:") else ("", build_reply_keyboard(new_node))
        return (msg + "\n\n" + t).strip(), kb

    if sub == "create_project":
        clear_pending_action()
        msg, new_node = _create_structured_biz_entry("Бизнес/Новые проекты", rest, "новый проект (в проработке)")
        st["category"] = new_node
        save_nav_state(st)
        t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:]) if new_node.startswith("dir:") else ("", build_reply_keyboard(new_node))
        return (msg + "\n\n" + t).strip(), kb

    if sub == "create_sub":
        clear_pending_action()
        if not cur_cat.startswith("dir:"):
            return "⚠️ Сначала откройте нужный проект или идею.", build_reply_keyboard(cur_cat)
        msg, new_node = _create_structured_biz_entry(cur_cat[4:], rest, "направление / модуль")
        st["category"] = new_node
        save_nav_state(st)
        t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:]) if new_node.startswith("dir:") else ("", build_reply_keyboard(new_node))
        return (msg + "\n\n" + t).strip(), kb

    if sub == "promote_cur":
        clear_pending_action()
        if cur_cat.startswith("dir:Бизнес/Новые идеи/"):
            rel_parts = _norm_rel_dir(cur_cat[4:]).split("/")
            proj_rel = "/".join(rel_parts[:3])
            msg, new_node = _move_biz_folder(proj_rel, "Бизнес/Новые проекты", "переведено в изучение как новый проект")
            st["category"] = new_node
            save_nav_state(st)
            t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:])
            return msg + "\n\n" + t, kb
        return "⚠️ Перевод в «Новые проекты» доступен из карточки идеи.", build_reply_keyboard(cur_cat)

    if sub == "archive_cur":
        clear_pending_action()
        if cur_cat.startswith("dir:Бизнес/Новые идеи/") or cur_cat.startswith("dir:Бизнес/Новые проекты/"):
            rel_parts = _norm_rel_dir(cur_cat[4:]).split("/")
            proj_rel = "/".join(rel_parts[:3])
            msg, new_node = _move_biz_folder(proj_rel, "Бизнес/Архивные проекты", "проект признан нереализуемым / закрыт")
            st["category"] = new_node
            save_nav_state(st)
            t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:])
            return msg + "\n\n" + t, kb
        return "⚠️ Откройте проект в «Новые проекты» или «Новые идеи», чтобы перенести его в архив.", build_reply_keyboard(cur_cat)

    if sub == "archive_named":
        clear_pending_action()
        found_rel = _find_project_rel_by_name(rest)
        if not found_rel:
            return f"⚠️ Проект «{_escape_tg_mentions(rest)}» не найден в Новых проектах или Новых идеях.", build_reply_keyboard(cur_cat)
        msg, new_node = _move_biz_folder(found_rel, "Бизнес/Архивные проекты", "команда оператора на архивацию")
        st["category"] = new_node
        save_nav_state(st)
        t, kb = _build_dynamic_dir_view_and_keyboard(new_node[4:])
        return msg + "\n\n" + t, kb

    if raw_arg.startswith("dir:"):
        clear_pending_action()
        rel = _norm_rel_dir(raw_arg[4:])
        target_p = _resolve_safe_vault_dir(rel)
        if target_p:
            target_p.mkdir(parents=True, exist_ok=True)
        new_node = f"dir:{rel}"
        st["category"] = new_node
        save_nav_state(st)
        return _build_dynamic_dir_view_and_keyboard(rel)

    cat = sub if sub in CATEGORY_KEYBOARDS else "main"
    clear_pending_action()
    st["category"] = cat
    save_nav_state(st)
    spec = CATEGORY_KEYBOARDS[cat]
    return spec["title"], build_reply_keyboard(cat)


MONTH_NAMES_NOM = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
    7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}
MONTH_PREP_TO_NUM = {
    "январе": 1, "феврале": 2, "марте": 3, "апреле": 4, "мае": 5, "июне": 6,
    "июле": 7, "августе": 8, "сентябре": 9, "октябре": 10, "ноябре": 11, "декабре": 12,
}
SECTION_HDR_RE = re.compile(
    r"^(?:" + r"\*\*" + P + r"\[\[)?[А-ЯЁA-Z][а-яёa-zA-Z\s]{2,30}(?:" + r"\*\*" + P + r"\]\])?\s*:\s*$"
)


def _month_ru_prep(m: int) -> str:
    names = {
        1: "январе", 2: "феврале", 3: "марте", 4: "апреле", 5: "мае", 6: "июне",
        7: "июле", 8: "августе", 9: "сентябре", 10: "октябре", 11: "ноябре", 12: "декабре",
    }
    return names.get(m, str(m))


def _month_ru_nom_lower(m: int) -> str:
    return MONTH_NAMES_NOM.get(m, str(m)).lower()


def _find_month_movement_note(vindex: FullVaultIndex, year: int, month: int) -> Optional[Path]:
    prep = _month_ru_prep(month)
    for stem in (f"Движение финансов в {prep} {year}", f"Движение финансов в {prep} {year} года"):
        p = vindex.find_note(stem)
        if p and p.exists():
            return p
    return None


def _extract_md_section(text: str, heading_substr: str, max_lines: int = 25) -> list[str]:
    lines = (text or "").splitlines()
    out: list[str] = []
    capturing = False
    cap_level = 2
    target_low = heading_substr.lower()
    for ln in lines:
        m = re.match(r"^(#{1,4})\s+(.*)$", ln.strip())
        if m:
            lvl = len(m.group(1))
            title = m.group(2).strip().lower()
            if capturing and lvl <= cap_level:
                break
            if (not capturing) and target_low in title:
                capturing = True
                cap_level = lvl
                continue
        elif capturing:
            s = ln.strip()
            if s and not s.startswith("<!--"):
                out.append(clean_for_telegram(s, max_len=160))
                if len(out) >= max_lines:
                    break
    return out


def _fmt_rub(val: Any) -> str:
    try:
        return f"{round(float(val or 0)):,}".replace(",", " ") + " руб."
    except Exception:
        return "0 руб."


def _load_ledger_with_pension(ref_day: date) -> list[dict[str, Any]]:
    if not LEDGER_PATH.exists():
        return []
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
        txs = list(data.get("transactions") or []) if isinstance(data, dict) else []
    except Exception:
        return []
    try:
        from bricks.finance_periods_and_debts import ensure_monthly_pension_in_txs
        txs = ensure_monthly_pension_in_txs(txs, ref_date=ref_day)
    except Exception:
        pass
    return txs


def render_obsidian_view(cfg: Config, vindex: FullVaultIndex, view_key: str, ref_day: Optional[date] = None) -> str:
    raw_key = (view_key or "").strip()
    key = raw_key.lower()
    today = ref_day or date.today()

    if key in ("yoro_day", "yoro_all"):
        from bricks.cognitive_bias_guard import render_yoro_telegram
        return render_yoro_telegram(ref_day=ref_day, full=(key == "yoro_all"))

    if key == "rhythm_view" or key.startswith("rhythm_view" + P):
        from bricks.operator_rhythm_engine import render_rhythm_telegram
        arg = raw_key.split(P, 1)[1] if P in raw_key else ""
        return render_rhythm_telegram(cfg, vindex, arg_text=arg, ref_day=ref_day)

    if key == "fin_task_bridge":
        from bricks.unified_core_orchestrator import render_finance_task_bridge_telegram
        return render_finance_task_bridge_telegram(cfg, vindex, ref_day=ref_day)

    if key == "core_status":
        from bricks.unified_core_orchestrator import render_core_status_telegram
        return render_core_status_telegram(cfg, vindex, ref_day=ref_day)

    if key in _DAY_TASKS_VIEW_KEYS_V66:
        from bricks.chrono_sync_engine import render_chrono_day_tasks_telegram
        return render_chrono_day_tasks_telegram(cfg, vindex, ref_day=ref_day)

    if key == "operator_efficiency":
        from bricks.operator_intelligence_engine import render_efficiency_telegram_summary
        return render_efficiency_telegram_summary(cfg, vindex, ref_day=ref_day)

    if key == "goal_cascade":
        from bricks.goal_cascade_engine import render_goal_cascade_telegram_summary
        return render_goal_cascade_telegram_summary(cfg, vindex, ref_day=ref_day)

    if key == "goals_70_90":
        from bricks.goal_cascade_engine import render_life_horizons_telegram_summary
        return render_life_horizons_telegram_summary(cfg, vindex, ref_day=ref_day)

    if key.startswith("note_in_cur "):
        note_q = raw_key[12:].strip().lower()
        cur_cat = str(load_nav_state().get("category") or "")
        found_p: Optional[Path] = None
        if cur_cat.startswith("dir:"):
            _, notes = _list_dir_entries(cur_cat[4:])
            for nf in notes:
                if nf.stem.lower() == note_q or nf.stem.lower().startswith(note_q):
                    found_p = nf
                    break
        if not found_p:
            found_p = vindex.find_note(raw_key[12:].strip())
        if not found_p or not found_p.exists():
            return f"Заметка «{_escape_tg_mentions(raw_key[12:].strip())}» не найдена."
        raw_n = found_p.read_text(encoding="utf-8-sig", errors="ignore")
        body = _escape_tg_mentions(clean_for_telegram(raw_n, max_len=3400))
        return f"📄 {_escape_tg_mentions(found_p.stem)}\n\n{body or '(заметка пока пуста)'}"

    if key == "car_todo":
        p = vindex.find_note("Требуется сделать в машине")
        if not p or not p.exists():
            return "Файл «Требуется сделать в машине.md» не найден в Obsidian."
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        plan = _extract_md_section(raw, "Ближайшие работы", max_lines=15)
        reg = _extract_md_section(raw, "Регламент ТО", max_lines=12)
        overdue = [ln for ln in reg if "🔴" in ln or "просрочено" in ln.lower()]
        lines = ["🔧 Машина: что требуется сделать (Требуется сделать в машине.md)", ""]
        if overdue:
            lines.append("Просрочено по регламенту ТО:")
            lines.extend(f"  {x}" for x in overdue[:6])
            lines.append("")
        lines.append("Ближайшие работы и план:")
        lines.extend(f"  {x}" for x in (plan[:12] or ["– активных пунктов в плане нет"]))
        return "\n".join(lines)[:3800]

    if key == "car_done":
        p_todo = vindex.find_note("Требуется сделать в машине")
        p_car = vindex.find_note("машин")
        lines = ["✅ Машина: выполненные работы и история", ""]
        if p_todo and p_todo.exists():
            raw_t = p_todo.read_text(encoding="utf-8-sig", errors="ignore")
            arch = _extract_md_section(raw_t, "Архив записей", max_lines=12)
            done_chk = [clean_for_telegram(ln, max_len=150) for ln in raw_t.splitlines() if re.match(r"^\s*[-*–]\s+\[[xX]\]", ln)]
            if done_chk:
                lines.append("Закрытые работы ([x]):")
                lines.extend(f"  {x}" for x in done_chk[:8])
                lines.append("")
            if arch:
                lines.append("Архив записей (Требуется сделать в машине.md):")
                lines.extend(f"  {x}" for x in arch[:10])
                lines.append("")
        if p_car and p_car.exists():
            raw_c = p_car.read_text(encoding="utf-8-sig", errors="ignore")
            parts = _extract_md_section(raw_c, "Запчасти, материалы и стоимость", max_lines=8)
            if parts:
                lines.append("Последние записи по запчастям (машин.md):")
                lines.extend(f"  {x}" for x in parts[:8])
        return "\n".join(lines)[:3800]

    if key == "car_analytics":
        p_car = vindex.find_note("машин")
        p_todo = vindex.find_note("Требуется сделать в машине")
        p_benz = vindex.find_note("Бенз")
        lines = ["📊 Аналитика авто: пробег, затраты и бензин", ""]
        if p_todo and p_todo.exists():
            raw_t = p_todo.read_text(encoding="utf-8-sig", errors="ignore")
            for ln in _extract_md_section(raw_t, "Регламент ТО", max_lines=5):
                if "пробег" in ln.lower():
                    lines.append(f"• {ln}")
                    break
        if p_car and p_car.exists():
            raw_c = p_car.read_text(encoding="utf-8-sig", errors="ignore")
            fin_s = _extract_md_section(raw_c, "Финансовая сводка", max_lines=10)
            if fin_s:
                lines.append("\nФинансовая сводка (машин.md):")
                lines.extend(f"  {x}" for x in fin_s[:10])
        if p_benz and p_benz.exists():
            raw_b = p_benz.read_text(encoding="utf-8-sig", errors="ignore")
            b_lines = [clean_for_telegram(x, max_len=145) for x in raw_b.splitlines() if x.strip() and not x.strip().startswith("#")][:8]
            if b_lines:
                lines.append("\nПоследние заправки (Бенз.md):")
                lines.extend(f"  – {x}" for x in b_lines[:6])
        lines.append("\nДля детальной таблицы затрат: /car_cost, для полного разбора топлива: /fuel.")
        return "\n".join(lines)[:3800]

    if key == "fin_active":
        return render_active_income_from_pzgo_salary(vindex, today)
    if key == "fin_passive":
        return render_passive_income_from_obsidian(cfg, vindex, today)
    if key == "fin_day":
        return render_period_finances(cfg, vindex, "day", today)
    if key == "fin_week":
        return render_period_finances(cfg, vindex, "week", today)
    if key == "fin_month":
        return render_period_finances(cfg, vindex, "month", today)
    if key in ("fin_year", "fin_year_summary"):
        return render_period_finances(cfg, vindex, "year", today)

    if key == "arch_note":
        p = vindex.find_note("Архитектор")
        if not p or not p.exists():
            return "Файл «Архитектор.md» не найден в Obsidian."
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        open_t = [clean_for_telegram(ln, max_len=145) for ln in raw.splitlines() if re.match(r"^\s*[-*–]\s+\[ \]", ln)]
        tail_l = [clean_for_telegram(ln, max_len=145) for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")][-8:]
        lines = ["📝 Бизнес -> Архитектор (Архитектор.md)", ""]
        if open_t:
            lines.append(f"Открытые задачи ({len(open_t)} шт.):")
            lines.extend(f"  {x}" for x in open_t[:6])
            lines.append("")
        lines.append("Последние записи:")
        lines.extend(f"  – {x}" for x in tail_l)
        return "\n".join(lines)[:3800]

    if key in ("pzgo", "pzgo_summary", "pzgo_tasks", "pzgo_staff", "pzgo_recent"):
        p = vindex.find_note("ПЗГО")
        if not p or not p.exists():
            return "Файл «ПЗГО.md» не найден в Obsidian."
        raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        all_lines = raw.splitlines()
        open_t = [clean_for_telegram(ln, max_len=150) for ln in all_lines if re.match(r"^\s*[-*–]\s+\[ \]", ln)]
        if key == "pzgo_tasks":
            lines = [f"📌 ПЗГО: открытые задачи ({len(open_t)} шт.)", ""]
            lines.extend(f"  {x}" for x in (open_t[:18] or ["– открытых задач в ПЗГО.md нет"]))
            return "\n".join(lines)[:3800]
        if key == "pzgo_staff":
            staff_kw = ("смен", "бригадир", "кпп", "контрол", "собаковод", "инструкц", "макарихин", "овечкин", "мазунин", "федоров", "коровин", "график", "сотрудник")
            st_hits = [clean_for_telegram(ln, max_len=150) for ln in all_lines if ln.strip() and any(w in ln.lower() for w in staff_kw)]
            lines = ["👥 ПЗГО: персонал, смены и дисциплина (ПЗГО.md)", ""]
            lines.extend(f"  – {x}" for x in (st_hits[-14:] or ["– профильных записей по персоналу не найдено"]))
            return "\n".join(lines)[:3800]
        if key == "pzgo_recent":
            rec = [clean_for_telegram(ln, max_len=150) for ln in all_lines if ln.strip() and not ln.strip().startswith("#")][-14:]
            lines = ["📝 ПЗГО: последние записи (ПЗГО.md)", ""]
            lines.extend(f"  – {x}" for x in rec)
            return "\n".join(lines)[:3800]
        rec = [clean_for_telegram(ln, max_len=145) for ln in all_lines if ln.strip() and not ln.strip().startswith("#")][-8:]
        lines = ["🏭 Бизнес -> ПЗГО: сводка (ПЗГО.md)", ""]
        lines.append(f"• Открытых задач: {len(open_t)}")
        if open_t:
            lines.extend(f"  {x}" for x in open_t[:6])
            lines.append("")
        lines.append("Последние события:")
        lines.extend(f"  – {x}" for x in rec[-6:])
        return "\n".join(lines)[:3800]

    if key == "plan_week":
        w_mon = today - timedelta(days=today.weekday())
        w_sun = w_mon + timedelta(days=6)
        w_stem = f"неделя с {w_mon.strftime('%d.%m.%Y')} по {w_sun.strftime('%d.%m.%Y')}"
        p_w = vindex.find_note(w_stem)
        if not p_w or not p_w.exists():
            cands = sorted(cfg.goals_dir.glob("неделя с *.md"), key=lambda x: x.stat().st_mtime, reverse=True)
            p_w = cands[0] if cands else None
        if not p_w or not p_w.exists():
            return f"Файл плана текущей недели ({w_stem}) не найден."
        raw_w = p_w.read_text(encoding="utf-8-sig", errors="ignore")
        open_w = [clean_for_telegram(ln, max_len=150) for ln in raw_w.splitlines() if re.match(r"^\s*[-*–]\s+\[ \]", ln)]
        done_w = [ln for ln in raw_w.splitlines() if re.match(r"^\s*[-*–]\s+\[[xX]\]", ln)]
        lines = [f"📆 План недели ({p_w.stem})", f"• Открыто: {len(open_w)} / Выполнено: {len(done_w)}", ""]
        lines.extend(f"  {x}" for x in (open_w[:16] or ["– все задачи недели закрыты"]))
        return "\n".join(lines)[:3800]

    if key == "plan_month":
        m_stem = f"План на {_month_ru_nom_lower(today.month)} {today.year}"
        p_m = vindex.find_note(m_stem)
        if not p_m or not p_m.exists():
            return f"Файл «{m_stem}.md» не найден в Obsidian."
        raw_m = p_m.read_text(encoding="utf-8-sig", errors="ignore")
        open_m = [clean_for_telegram(ln, max_len=150) for ln in raw_m.splitlines() if re.match(r"^\s*[-*–]\s+\[ \]", ln)]
        hdrs_m = [clean_for_telegram(ln, max_len=130) for ln in raw_m.splitlines() if ln.strip().startswith(("## ", "### "))]
        lines = [f"🗓️ План месяца ({p_m.stem})", f"• Открытых пунктов: {len(open_m)}", ""]
        if open_m:
            lines.extend(f"  {x}" for x in open_m[:15])
        elif hdrs_m:
            lines.extend(f"  • {x}" for x in hdrs_m[:15])
        return "\n".join(lines)[:3800]

    if key == "plan_year":
        p_y = vindex.find_note("План на 2027 год") or vindex.find_note(f"План на {today.year} год")
        if not p_y or not p_y.exists():
            return "Файл годового плана («План на 2027 год.md») не найден."
        raw_y = p_y.read_text(encoding="utf-8-sig", errors="ignore")
        lines = [f"📅 Годовой план ({p_y.stem})", ""]
        for ln in raw_y.splitlines():
            s = ln.strip()
            if s.startswith(("## ", "### ")) or re.match(r"^[-*–]\s+\[ \]", s):
                lines.append("  " + clean_for_telegram(s, max_len=140))
                if len(lines) >= 24:
                    break
        return "\n".join(lines)[:3800]

    if key in ("goals", "goals_55"):
        p55 = vindex.find_note("Цели на 55 лет")
        if not p55 or not p55.exists():
            return "Файл «Цели на 55 лет.md» не найден в Obsidian."
        raw55 = p55.read_text(encoding="utf-8-sig", errors="ignore")
        lines = ["🎯 Цели на 55 лет (горизонт до 21.01.2031)", ""]
        for ln in raw55.splitlines():
            s = ln.strip()
            if s.startswith(("## ", "### ")) or re.match(r"^[-*–]\s+\[ \]", s):
                lines.append("  " + clean_for_telegram(s, max_len=140))
                if len(lines) >= 24:
                    break
        return "\n".join(lines)[:3800]

    if key == "house_notes":
        t_dir = cfg.vault_root / "Тарасково"
        lines = ["📝 Заметки по дому и папке Тарасково\\", ""]
        if t_dir.exists():
            files = sorted(t_dir.glob("*.md"))
            lines.append(f"Файлы в папке Тарасково ({len(files)} шт.):")
            for f in files[:10]:
                lines.append(f"  – {_escape_tg_mentions(f.stem)}")
            lines.append("")
        p_h = vindex.find_note("Мой дом")
        if p_h and p_h.exists():
            raw_h = p_h.read_text(encoding="utf-8-sig", errors="ignore")
            tail_h = [clean_for_telegram(x, max_len=145) for x in raw_h.splitlines() if x.strip() and not x.strip().startswith(("<!--", "#"))][-8:]
            lines.append("Последние записи в Мой дом.md:")
            lines.extend(f"  – {x}" for x in tail_h)
        return "\n".join(lines)[:3800]

    return f"Неизвестный срез Obsidian: {_escape_tg_mentions(raw_key)}"


EXPENSE_FACT_VERBS_RE = re.compile(
    _alt([
        r"потрач\w*", r"потратил\w*", r"купил\w*", r"куплен\w*", r"закупил\w*",
        r"оплатил\w*", r"оплачен\w*", r"заплатил\w*", r"заправил\w*", r"отдал\w*",
        r"перевел\w*", r"перевёл\w*", r"списал\w*", r"вышл[оа]\s+на", r"обошл\w*", r"чек\s+на",
    ]) + r"\s+[^0-9\r\n]{0,35}?(\d[\d\s]{0,9}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)
EXPENSE_PREP_RE = re.compile(
    r"\b" + _alt([r"на\s+сумму", r"на", r"за"]) + r"\s+(\d[\d\s]{0,9}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)
INCOME_FACT_VERBS_RE = re.compile(
    _alt([r"получил\w*", r"поступил\w*", r"зачислил\w*", r"выплатил\w*", r"пришл[оаи]\s+[^0-9\r\n]{0,20}", r"доход\s+"])
    + r"\s*[^0-9\r\n]{0,30}?(\d[\d\s]{0,9}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)
PLAN_OR_REFUSAL_RE = re.compile(
    _alt([
        r"не\s+удалось", r"не\s+выдал", r"отложен", r"отказал", r"завтра", r"план\w*",
        r"нужно\s+", r"надо\s+", r"требуется\s+", r"примерно\s+на", r"ориентировоч",
        r"цель\s+", r"хочу\s+", r"прогноз", r"должен\s+", r"возврат\s+\d", r"если\s+",
        r"порог\s+", r"лимит\s+", r"выручк", r"прибыл", r"бюджет\s+на",
    ]),
    flags=re.IGNORECASE,
)
SKIP_SECTION_TITLES = (
    "журнал результатов дня",
    "сводка изменений за день",
    "вектор к целям",
    "незавершенные задачи",
    "незавершённые задачи",
    "подготовка на завтра",
    "план на завтра",
    "ключевые инсайты",
    "отклонения",
    "задачи дня",
)
MOV_DATE_LINE_RE = re.compile(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*(.*)$")
MOV_SUM_CLEAN_RE = re.compile(r"^([+\-])\s+(\d)")






def _normalize_op_body(body: str) -> str:
    s = (body or "").strip()
    if re.match(r"^[-*–•]\s+[+\-]", s) or re.match(r"^[*–•]\s+", s):
        s = re.sub(r"^[-*–•]\s+", "", s, count=1).strip()
    s = MOV_SUM_CLEAN_RE.sub(r"\1\2", s)
    return s


def _parse_op_sign_amount(body: str) -> tuple[bool, float]:
    s = _normalize_op_body(body).lower()
    m = re.match(r"^([+\-]?)\s*(\d[\d\s]{0,10}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]), s)
    if not m:
        return False, 0.0
    is_inc = (m.group(1) == "+")
    val = float(m.group(2).replace(" ", "").replace(",", "."))
    return is_inc, val


def _op_dedup_key(body: str) -> str:
    is_inc, val = _parse_op_sign_amount(body)
    if val > 0:
        return f"{'+' if is_inc else '-'}{round(val)}"
    return _normalize_op_body(body).lower()[:60]


def _parse_ru_date_safe(d_s: str) -> Optional[date]:
    try:
        return datetime.strptime(d_s.strip(), "%d.%m.%Y").date()
    except Exception:
        return None


def _infer_ym_from_filename(stem: str) -> Optional[tuple[int, int]]:
    low = (stem or "").lower()
    m_y = re.search(r"(20\d{2})", low)
    if not m_y:
        return None
    y = int(m_y.group(1))
    for prep, num in MONTH_PREP_TO_NUM.items():
        if prep in low:
            return y, num
    return None


def _first_day_next_month(y: int, m: int) -> date:
    return date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)


def _format_money_space(val: float) -> str:
    return f"{round(float(val or 0)):,}".replace(",", " ") + " руб."


def normalize_movement_file_grouped_by_date(
    mov_p: Path,
    extra_ops: Optional[list[tuple[str, str]]] = None,
    ref_today: Optional[date] = None,
) -> tuple[bool, list[str]]:
    if not mov_p or not mov_p.exists():
        return False, []
    today = ref_today or date.today()
    raw_mov = mov_p.read_text(encoding="utf-8-sig", errors="ignore")
    nl_m = "\r\n" if "\r\n" in raw_mov else "\n"

    header_lines: list[str] = []
    date_ops: dict[str, list[str]] = {}
    date_seen_keys: dict[str, set[str]] = {}
    cur_date: Optional[str] = None
    seen_body = False

    def _add_item(d_s: str, raw_body: str) -> bool:
        b = _normalize_op_body(raw_body)
        if not b:
            return False
        if d_s not in date_ops:
            date_ops[d_s] = []
            date_seen_keys[d_s] = set()
        dk = _op_dedup_key(b)
        if dk in date_seen_keys[d_s]:
            return False
        date_seen_keys[d_s].add(dk)
        date_ops[d_s].append(b)
        return True

    for ln in raw_mov.splitlines():
        st = ln.strip()
        if not st:
            continue
        if (not seen_body) and ("Ежемесячный контроль" in st or st.startswith("#")):
            header_lines.append(st)
            continue
        if st.startswith(("📊 Итог за неделю", "📅 Итог за ", "📈 Итог за ", "💰 Итог за ", "Итог за неделю", "Итог за месяц")):
            seen_body = True
            cur_date = None
            continue
        m_d = MOV_DATE_LINE_RE.match(st)
        if m_d:
            seen_body = True
            d_s, rest = m_d.group(1), m_d.group(2).strip()
            cur_date = d_s
            if d_s not in date_ops:
                date_ops[d_s] = []
                date_seen_keys[d_s] = set()
            if rest:
                _add_item(d_s, rest)
            continue
        if cur_date:
            _add_item(cur_date, st)

    added_list: list[str] = []
    for d_s, op_body in (extra_ops or []):
        if _add_item(d_s, op_body):
            added_list.append(f"[[{d_s}]] -> {_normalize_op_body(op_body)}")

    dated_pairs: list[tuple[date, str]] = []
    for d_s, items in date_ops.items():
        if not items:
            continue
        dt_v = _parse_ru_date_safe(d_s)
        if dt_v:
            dated_pairs.append((dt_v, d_s))
    dated_pairs.sort(key=lambda x: x[0], reverse=True)

    ym = _infer_ym_from_filename(mov_p.stem)
    if ym is None and dated_pairs:
        ym = (dated_pairs[0][0].year, dated_pairs[0][0].month)

    week_stats: dict[tuple[date, date], dict[str, float]] = {}
    month_inc = 0.0
    month_exp = 0.0
    month_cnt = 0
    date_to_week: dict[date, tuple[date, date]] = {}

    if ym is not None:
        m_start = date(ym[0], ym[1], 1)
        m_end = _first_day_next_month(ym[0], ym[1]) - timedelta(days=1)
    else:
        m_start = m_end = today

    for dt_v, d_s in dated_pairs:
        w_mon = dt_v - timedelta(days=dt_v.weekday())
        w_sun = w_mon + timedelta(days=6)
        w_disp_start = max(w_mon, m_start) if ym else w_mon
        w_disp_end = min(w_sun, m_end) if ym else w_sun
        w_key = (w_disp_start, w_disp_end)
        date_to_week[dt_v] = w_key
        ws = week_stats.setdefault(w_key, {"inc": 0.0, "exp": 0.0, "cnt": 0, "close_day": min(w_sun, m_end).toordinal()})
        for it in date_ops.get(d_s) or []:
            is_inc, val = _parse_op_sign_amount(it)
            if val <= 0:
                continue
            ws["cnt"] += 1
            month_cnt += 1
            if is_inc:
                ws["inc"] += val
                month_inc += val
            else:
                ws["exp"] += val
                month_exp += val

    out_lines: list[str] = []
    if header_lines:
        out_lines.extend(header_lines)
    else:
        out_lines.append("[[Ежемесячный контроль движения средств]]")
    out_lines.append("")

    if ym is not None and today >= _first_day_next_month(ym[0], ym[1]) and month_cnt > 0:
        m_nom = MONTH_NAMES_NOM.get(ym[1], str(ym[1]))
        m_bal = month_inc - month_exp
        bal_sgn = "+" if m_bal >= 0 else "-"
        out_lines.append(
            f"📅 Итог за {m_nom} {ym[0]}: доходы +{_format_money_space(month_inc)} / расходы -{_format_money_space(month_exp)} / баланс {bal_sgn}{_format_money_space(abs(m_bal))} (операций: {month_cnt})"
        )
        out_lines.append("")

    emitted_weeks: set[tuple[date, date]] = set()
    for dt_v, d_s in dated_pairs:
        w_key = date_to_week.get(dt_v)
        if w_key and w_key not in emitted_weeks:
            emitted_weeks.add(w_key)
            ws = week_stats[w_key]
            close_dt = date.fromordinal(int(ws["close_day"]))
            if today > close_dt and ws["cnt"] > 0:
                ws_s = w_key[0].strftime("%d.%m.%Y")
                ws_e = w_key[1].strftime("%d.%m.%Y")
                parts_w = []
                if ws["inc"] > 0:
                    parts_w.append(f"доходы +{_format_money_space(ws['inc'])}")
                if ws["exp"] > 0 or not parts_w:
                    parts_w.append(f"расходы -{_format_money_space(ws['exp'])}")
                out_lines.append(f"📊 Итог за неделю ([[{ws_s}]] - [[{ws_e}]]): {', '.join(parts_w)}, операций: {int(ws['cnt'])}")
                out_lines.append("")
        out_lines.append(f"[[{d_s}]]")
        for it in date_ops.get(d_s) or []:
            out_lines.append(f"- {it}")
        out_lines.append("")

    new_text = ensure_clickable_dates_in_md(nl_m.join(out_lines).rstrip() + nl_m)
    if new_text == raw_mov:
        return False, added_list
    backup_file(mov_p, tag="periodic_fin_reports")
    atomic_write_text(mov_p, new_text)
    return True, added_list


def _cleanup_accidental_year_word_duplicates(vindex: FullVaultIndex, year: int) -> list[str]:
    removed: list[str] = []
    for m_num in range(1, 13):
        prep = _month_ru_prep(m_num)
        p_orig = vindex.find_note(f"Движение финансов в {prep} {year} года")
        p_dup = vindex.find_note(f"Движение финансов в {prep} {year}")
        if p_orig and p_orig.exists() and p_dup and p_dup.exists() and p_orig.resolve() != p_dup.resolve():
            backup_file(p_dup, tag="dup_month_cleanup")
            p_dup.unlink()
            removed.append(p_dup.name)
    return removed


def rebuild_all_year_movements_and_links(
    cfg: Config,
    vindex: FullVaultIndex,
    year: Optional[int] = None,
    ref_today: Optional[date] = None,
) -> dict[str, Any]:
    today = ref_today or date.today()
    target_y = year or today.year

    removed_dups = _cleanup_accidental_year_word_duplicates(vindex, target_y)
    if removed_dups:
        vindex = FullVaultIndex.build(cfg)

    txs = _load_ledger_with_pension(today)
    by_month_ops: dict[int, list[tuple[str, str]]] = {}
    by_month_totals: dict[int, dict[str, float]] = {}
    year_inc = 0.0
    year_exp = 0.0
    year_cnt = 0

    for t in txs:
        if not isinstance(t, dict):
            continue
        d_iso = str(t.get("date_iso") or t.get("date") or "")
        y_v = int(t.get("year") or (int(d_iso[:4]) if len(d_iso) >= 4 and d_iso[:4].isdigit() else 0))
        m_v = int(t.get("month") or (int(d_iso[5:7]) if len(d_iso) >= 7 and d_iso[5:7].isdigit() else 0))
        if y_v != target_y or not (1 <= m_v <= 12):
            continue
        amt = abs(float(t.get("amount_rub") or t.get("amount") or 0.0))
        if amt <= 0:
            continue
        is_inc = str(t.get("tx_type") or "").startswith("income")
        year_cnt += 1
        mt = by_month_totals.setdefault(m_v, {"inc": 0.0, "exp": 0.0, "cnt": 0})
        mt["cnt"] += 1
        if is_inc:
            year_inc += amt
            mt["inc"] += amt
        else:
            year_exp += amt
            mt["exp"] += amt

        d_str = str(t.get("date_str") or "")
        if not d_str and len(d_iso) >= 10:
            try:
                d_str = datetime.strptime(d_iso[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
            except Exception:
                continue
        if not d_str:
            continue
        amt_sp = f"{round(amt):,}".replace(",", " ")
        sign = "+" if is_inc else "-"
        cat = str(t.get("category") or "Прочее").strip()
        desc = clean_for_telegram(str(t.get("description") or cat), max_len=220)
        by_month_ops.setdefault(m_v, []).append((d_str, f"{sign}{amt_sp} руб. - {cat}: {desc}"))

    created_files: list[str] = []
    updated_files: list[str] = []
    month_stems: list[tuple[int, str]] = []

    for m_num in range(12, 0, -1):
        existing_p = _find_month_movement_note(vindex, target_y, m_num)
        ops_m = by_month_ops.get(m_num) or []
        if existing_p and existing_p.exists():
            ch, _ = normalize_movement_file_grouped_by_date(existing_p, extra_ops=None, ref_today=today)
            if ch:
                updated_files.append(existing_p.stem)
            month_stems.append((m_num, existing_p.stem))
        elif ops_m:
            m_stem = f"Движение финансов в {_month_ru_prep(m_num)} {target_y}"
            new_p = cfg.daily_dir / f"{m_stem}.md"
            atomic_write_text(new_p, "[[Ежемесячный контроль движения средств]]\n\n")
            normalize_movement_file_grouped_by_date(new_p, extra_ops=ops_m, ref_today=today)
            created_files.append(m_stem)
            month_stems.append((m_num, m_stem))

    ctrl_p = vindex.find_note("Ежемесячный контроль движения средств")
    ctrl_updated = False
    if ctrl_p and ctrl_p.exists() and month_stems:
        raw_c = ctrl_p.read_text(encoding="utf-8-sig", errors="ignore")
        nl_c = "\r\n" if "\r\n" in raw_c else "\n"
        lines_c = raw_c.splitlines()
        existing_low = {ln.strip().lower() for ln in lines_c}
        missing_links = [f"[[{st}]]" for _, st in month_stems if f"[[{st}]]".lower() not in existing_low]
        if missing_links:
            ins_c = 0
            for i, ln in enumerate(lines_c[:10]):
                if "Финансовый учет" in ln:
                    ins_c = i + 1
                    break
            while ins_c < len(lines_c) and not lines_c[ins_c].strip():
                ins_c += 1
            new_lines_c = lines_c[:ins_c] + missing_links + lines_c[ins_c:]
            upd_c = nl_c.join(new_lines_c) + (nl_c if raw_c.endswith(("\n", "\r\n")) else "")
            if upd_c != raw_c:
                backup_file(ctrl_p, tag="monthly_ctrl_links")
                atomic_write_text(ctrl_p, upd_c)
                ctrl_updated = True

    fin_p = vindex.find_note("Финансовый учет")
    fin_updated = False
    if fin_p and fin_p.exists():
        raw_fin = fin_p.read_text(encoding="utf-8-sig", errors="ignore")
        nl_f = "\r\n" if "\r\n" in raw_fin else "\n"
        lines_f = raw_fin.splitlines()
        mov_link_re = re.compile(r"^\[\[Движение финансов в [^\]]+\]\]$")
        has_ctrl_link = any("[[Ежемесячный контроль движения средств]]" in ln for ln in lines_f[:35])

        cleaned_f: list[str] = []
        inserted_ctrl = False
        for ln in lines_f:
            if mov_link_re.match(ln.strip()):
                if (not has_ctrl_link) and (not inserted_ctrl):
                    cleaned_f.append("[[Ежемесячный контроль движения средств]]")
                    inserted_ctrl = True
                continue
            cleaned_f.append(ln)

        start_mk = f"<!-- AUTO_PERIODIC_FIN_START_{target_y} -->"
        end_mk = f"<!-- AUTO_PERIODIC_FIN_END_{target_y} -->"
        sec_lines = [
            start_mk,
            f"## 📊 Помесячные и годовые итоги ({target_y})",
        ]
        if today >= date(target_y + 1, 1, 1) and year_cnt > 0:
            y_bal = year_inc - year_exp
            ysgn = "+" if y_bal >= 0 else "-"
            y_sr = (y_bal / year_inc * 100.0) if year_inc > 0 else 0.0
            sec_lines.append(
                f"🏆 **Итог за {target_y} год (закрыт):** доходы +{_format_money_space(year_inc)} / расходы -{_format_money_space(year_exp)} / баланс {ysgn}{_format_money_space(abs(y_bal))} / сбережения {y_sr:.1f}% (операций: {year_cnt})"
            )
        else:
            sec_lines.append(
                f"– текущий год {target_y} в работе (годовой итог зафиксируется автоматически [[01.01.{target_y + 1}]])."
            )

        for m_num in range(12, 0, -1):
            if today < _first_day_next_month(target_y, m_num):
                continue
            mt = by_month_totals.get(m_num)
            if not mt or mt["cnt"] <= 0:
                continue
            m_nom = MONTH_NAMES_NOM.get(m_num, str(m_num))
            m_inc, m_exp = mt["inc"], mt["exp"]
            m_bal = m_inc - m_exp
            msgn = "+" if m_bal >= 0 else "-"
            m_sr = (m_bal / m_inc * 100.0) if m_inc > 0 else 0.0
            m_link_p = _find_month_movement_note(vindex, target_y, m_num)
            m_lbl = f"[[{m_link_p.stem}{P}{m_nom} {target_y}]]" if m_link_p else f"{m_nom} {target_y}"
            sec_lines.append(
                f"– 📅 {m_lbl}: доходы +{_format_money_space(m_inc)} / расходы -{_format_money_space(m_exp)} / баланс {msgn}{_format_money_space(abs(m_bal))} (сбережения {m_sr:.1f}%, опер.: {int(mt['cnt'])})"
            )
        sec_lines.append(end_mk)

        joined_f = nl_f.join(cleaned_f)
        rx_auto = re.compile(re.escape(start_mk) + r"[\s\S]*?" + re.escape(end_mk))
        block_txt = nl_f.join(sec_lines)
        if rx_auto.search(joined_f):
            upd_fin = rx_auto.sub(lambda _: block_txt, joined_f, count=1)
        else:
            lines_t = joined_f.splitlines()
            ins_idx = next((i for i, ln in enumerate(lines_t) if "Сводка по месяцам" in ln), -1)
            if ins_idx == -1:
                ins_idx = next((i + 1 for i, ln in enumerate(lines_t) if "Годовой семейный бюджет" in ln), len(lines_t))
            new_l_t = lines_t[:ins_idx] + ["", *sec_lines, ""] + lines_t[ins_idx:]
            upd_fin = nl_f.join(new_l_t)

        if raw_fin.endswith(("\n", "\r\n")) and not upd_fin.endswith(("\n", "\r\n")):
            upd_fin += nl_f
        if upd_fin != raw_fin:
            backup_file(fin_p, tag="fin_analytics_clean")
            atomic_write_text(fin_p, upd_fin)
            fin_updated = True

    return {
        "removed_duplicates": removed_dups,
        "created": created_files,
        "updated": updated_files,
        "months_total": len(month_stems),
        "ctrl_index_updated": ctrl_updated,
        "fin_analytics_updated": fin_updated,
    }



# ==============================================================================
# PZGO_SALARY_MONTHLY_TOTALS_V1 (Вкладка «Зарплата на ПЗГО.md»)
# - Убирает недельные и верхние календарные строки «получено за период»
# - Суммирует выплаты строго по блокам месяца начисления («В ноябре 2026 ...»)
# - Ставит «Итого за <месяц> <год>: <сумма> руб.» строго ниже выплат месяца
# ==============================================================================

PZGO_MONTH_TO_NOM_LOWER = {
    "январе": "январь", "январь": "январь",
    "феврале": "февраль", "февраль": "февраль",
    "марте": "март", "март": "март",
    "апреле": "апрель", "апрель": "апрель",
    "мае": "май", "май": "май",
    "июне": "июнь", "июнь": "июнь",
    "июле": "июль", "июль": "июль",
    "августе": "август", "август": "август",
    "сентябре": "сентябрь", "сентябрь": "сентябрь",
    "октябре": "октябрь", "октябрь": "октябрь",
    "ноябре": "ноябрь", "ноябрь": "ноябрь",
    "декабре": "декабрь", "декабрь": "декабрь",
}

PZGO_MONTH_HDR_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\*\*)?(?:[Вв]о?\s+)?"
    + "(" + P.join(sorted(PZGO_MONTH_TO_NOM_LOWER.keys(), key=len, reverse=True)) + ")"
    + r"\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)

PZGO_PAYOUT_LINE_RE = re.compile(
    r"^([ \t]*)" + _alt([r"\d+[.)]", r"[-*–•]"]) + r"\s+(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\s*[-–:+]?\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\b",
    flags=re.IGNORECASE,
)

PZGO_OLD_PERIOD_SUMMARY_RE = re.compile(
    r"^[ \t]*(?:📊\s*)?Итого?\s+за\s+" + _alt([r"неделю\b[^\r\n]*", r"[а-яё]+\s+20\d{2}\s*\([^)]*\)\s*:\s*получено\s+за\s+период\b[^\r\n]*"]),
    flags=re.IGNORECASE,
)

PZGO_INLINE_MONTH_TOTAL_RE = re.compile(
    r"^[ \t]*(?:📊\s*)?(?:\*\*)?Итого?\s+за\s+[а-яё]+\s+20\d{2}\s*:\s*",
    flags=re.IGNORECASE,
)


def _format_salary_rub(amount: float) -> str:
    rounded = round(float(amount or 0.0), 2)
    whole = int(rounded)
    frac = round((rounded - whole) * 100)
    if frac >= 100:
        whole += 1
        frac = 0
    whole_s = f"{whole:,}".replace(",", " ")
    if frac == 0:
        return f"{whole_s} руб."
    return f"{whole_s},{frac:02d} руб."


def update_pzgo_salary_monthly_totals(cfg: Config, vindex: FullVaultIndex) -> dict[str, Any]:
    sal_p = vindex.find_note("Зарплата на ПЗГО")
    if not sal_p or not sal_p.exists():
        return {"found": False, "updated": False, "removed_period_lines": 0, "months": []}

    raw = sal_p.read_text(encoding="utf-8-sig", errors="ignore")
    nl_s = "\r\n" if "\r\n" in raw else "\n"
    src_lines = raw.splitlines()

    cleaned_lines: list[str] = []
    removed_period_lines = 0
    for ln in src_lines:
        if PZGO_OLD_PERIOD_SUMMARY_RE.match(ln):
            removed_period_lines += 1
            continue
        cleaned_lines.append(ln)

    out_lines: list[str] = []
    cur_month_nom: Optional[str] = None
    cur_year: Optional[str] = None
    cur_sum: float = 0.0
    cur_payout_cnt: int = 0
    cur_indent: Optional[str] = None
    pending_blanks: list[str] = []
    months_summary: list[str] = []

    def _flush_month() -> None:
        nonlocal cur_month_nom, cur_year, cur_sum, cur_payout_cnt, cur_indent, pending_blanks
        if cur_month_nom and cur_year and cur_payout_cnt > 0:
            ind_use = cur_indent if cur_indent is not None else "\t"
            tot_line = f"{ind_use}Итого за {cur_month_nom} {cur_year}: {_format_salary_rub(cur_sum)}"
            out_lines.append(tot_line)
            months_summary.append(f"{cur_month_nom} {cur_year}: {_format_salary_rub(cur_sum)} ({cur_payout_cnt})")
        if pending_blanks:
            out_lines.extend(pending_blanks)
            pending_blanks = []
        cur_month_nom = None
        cur_year = None
        cur_sum = 0.0
        cur_payout_cnt = 0
        cur_indent = None

    for ln in cleaned_lines:
        st = ln.strip()

        if PZGO_INLINE_MONTH_TOTAL_RE.match(ln):
            continue

        is_unindented = (len(ln) - len(ln.lstrip(" \t"))) == 0
        m_hdr = PZGO_MONTH_HDR_RE.match(st) if (is_unindented and st) else None
        if m_hdr:
            _flush_month()
            cur_month_nom = PZGO_MONTH_TO_NOM_LOWER.get(m_hdr.group(1).lower(), m_hdr.group(1).lower())
            cur_year = m_hdr.group(2)
            cur_sum = 0.0
            cur_payout_cnt = 0
            cur_indent = None
            out_lines.append(ln)
            continue

        if cur_month_nom is not None:
            if not st:
                pending_blanks.append(ln)
                continue
            m_pay = PZGO_PAYOUT_LINE_RE.match(ln)
            if m_pay:
                if pending_blanks:
                    out_lines.extend(pending_blanks)
                    pending_blanks = []
                if cur_indent is None:
                    cur_indent = m_pay.group(1)
                int_part = m_pay.group(2).replace(" ", "").replace("\u00a0", "")
                frac_part = m_pay.group(3) or ""
                val = float(f"{int_part}.{frac_part}" if frac_part else int_part)
                cur_sum += val
                cur_payout_cnt += 1
                out_lines.append(ln)
                continue
            if ln[:1] in (" ", "\t"):
                if pending_blanks:
                    out_lines.extend(pending_blanks)
                    pending_blanks = []
                out_lines.append(ln)
                continue
            _flush_month()
            out_lines.append(ln)
            continue

        out_lines.append(ln)

    _flush_month()

    new_text = ensure_clickable_dates_in_md(nl_s.join(out_lines).rstrip() + nl_s)
    if new_text == raw:
        return {"found": True, "updated": False, "removed_period_lines": removed_period_lines, "months": months_summary}

    backup_file(sal_p, tag="pzgo_salary_totals")
    atomic_write_text(sal_p, new_text)
    return {"found": True, "updated": True, "removed_period_lines": removed_period_lines, "months": months_summary}

# ==============================================================================
# ACTIVE_INCOME_FROM_PZGO_SALARY_V1 (Кнопка «💼 Активный доход» из Зарплата на ПЗГО.md)
# ==============================================================================
PZGO_NOM_TO_NUM = {
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}

PZGO_LOCAL_MONTH_MAP = {
    "январе": "январь", "январь": "январь",
    "феврале": "февраль", "февраль": "февраль",
    "марте": "март", "март": "март",
    "апреле": "апрель", "апрель": "апрель",
    "мае": "май", "май": "май",
    "июне": "июнь", "июнь": "июнь",
    "июле": "июль", "июль": "июль",
    "августе": "август", "август": "август",
    "сентябре": "сентябрь", "сентябрь": "сентябрь",
    "октябре": "октябрь", "октябрь": "октябрь",
    "ноябре": "ноябрь", "ноябрь": "ноябрь",
    "декабре": "декабрь", "декабрь": "декабрь",
}

ACTIVE_SALARY_HDR_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\*\*)?(?:[Вв]о?\s+)?"
    + "(" + P.join(sorted(PZGO_LOCAL_MONTH_MAP.keys(), key=len, reverse=True)) + ")"
    + r"\s+(20\d{2})(?:\s*года?)?(.*)$",
    flags=re.IGNORECASE,
)

ACTIVE_SALARY_PAY_RE = re.compile(
    r"^[ \t]*(?:" + _alt([r"\d+[.)]", r"[-*–•]"]) + r"\s+)?(?:\[\[)?\d{2}\.\d{2}\.\d{4}(?:\]\])?\s*[-–:+]?\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\b",
    flags=re.IGNORECASE,
)

ACTIVE_SALARY_TOTAL_LINE_RE = re.compile(
    r"^[ \t]*(?:📊\s*)?(?:\*\*)?Итого?\s+за\s+[а-яё]+\s+20\d{2}\s*:\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\b",
    flags=re.IGNORECASE,
)


def _fmt_salary_amount_ru(amount: float) -> str:
    rounded = round(float(amount or 0.0), 2)
    whole = int(rounded)
    frac = round((rounded - whole) * 100)
    if frac >= 100:
        whole += 1
        frac = 0
    whole_s = f"{whole:,}".replace(",", " ")
    if frac == 0:
        return f"{whole_s} руб."
    return f"{whole_s},{frac:02d} руб."


def _clean_accrual_note(raw_tail: str) -> str:
    s = clean_for_telegram(raw_tail or "", max_len=160).strip(" :;-–,")
    if not s:
        return ""
    s = re.sub(r"^насчитано\b", "начислено", s, flags=re.IGNORECASE)
    if s.endswith(".") and not s.lower().endswith("руб."):
        s = s.rstrip(".")
    return s


def parse_pzgo_salary_months(raw_text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None:
            eff_total = cur["payout_sum"] if cur["payout_cnt"] > 0 else cur["fallback_total"]
            cur["total_rub"] = round(float(eff_total), 2)
            if cur["total_rub"] > 0 or cur["accrual_note"]:
                records.append(cur)
        cur = None

    for ln in (raw_text or "").splitlines():
        st = ln.strip()
        if not st:
            continue
        if "получено за период" in st.lower():
            continue

        is_unindented = (len(ln) - len(ln.lstrip(" \t"))) == 0
        m_hdr = ACTIVE_SALARY_HDR_RE.match(st) if is_unindented else None
        if m_hdr:
            _flush()
            m_nom = PZGO_LOCAL_MONTH_MAP.get(m_hdr.group(1).lower(), m_hdr.group(1).lower())
            y_num = int(m_hdr.group(2))
            m_num = PZGO_NOM_TO_NUM.get(m_nom, 0)
            note_s = _clean_accrual_note(m_hdr.group(3))
            cur = {
                "year": y_num,
                "month": m_num,
                "month_nom": m_nom,
                "accrual_note": note_s,
                "payout_sum": 0.0,
                "payout_cnt": 0,
                "fallback_total": 0.0,
                "total_rub": 0.0,
            }
            continue

        if cur is not None:
            m_tot = ACTIVE_SALARY_TOTAL_LINE_RE.match(ln)
            if m_tot:
                ip = m_tot.group(1).replace(" ", "").replace("\u00a0", "")
                fp = m_tot.group(2) or ""
                cur["fallback_total"] = float(f"{ip}.{fp}" if fp else ip)
                continue
            m_pay = ACTIVE_SALARY_PAY_RE.match(ln)
            if m_pay:
                ip = m_pay.group(1).replace(" ", "").replace("\u00a0", "")
                fp = m_pay.group(2) or ""
                val = float(f"{ip}.{fp}" if fp else ip)
                cur["payout_sum"] += val
                cur["payout_cnt"] += 1
                continue
            if ln[:1] not in (" ", "\t"):
                _flush()

    _flush()
    dedup: dict[tuple[int, int], dict[str, Any]] = {}
    for r in records:
        k = (int(r["year"]), int(r["month"]))
        if k not in dedup:
            dedup[k] = r
        else:
            dedup[k]["total_rub"] = round(dedup[k]["total_rub"] + r["total_rub"], 2)
            dedup[k]["payout_cnt"] += r["payout_cnt"]
            if r["accrual_note"] and not dedup[k]["accrual_note"]:
                dedup[k]["accrual_note"] = r["accrual_note"]
    out_list = list(dedup.values())
    out_list.sort(key=lambda x: (x["year"], x["month"]), reverse=True)
    return out_list



# ==============================================================================
# PASSIVE_AND_FULL_DAY_FIN_V1
# - Истинный пассивный доход из «Право\пенсион.md» и вкладок «Ежемесячный контроль»
#   (пенсия, боевые ~4800, найм жилья ~1100, будущие инвестиции; БЕЗ возвратов/долгов)
# - Полный учет ВСЕХ фактических движений дня (поступления + траты) из дневника,
#   «Зарплата на ПЗГО.md», «пенсион.md» и «Движение финансов»
# ==============================================================================

PASSIVE_EXCLUDE_KW = (
    "возврат", "вернул", "останин", "за автомат", "долг", "зарплат", "аванс",
    "отпускн", "пзго", "кэшбэк", "кешбэк", "автоучет", "автоучёт", "не удалось", "отложен",
)

PASSIVE_INVEST_KW = (
    "дивиденд", "купон", "облигац", "акци", "ценные бумаг", "ценных бумаг",
    "депозит", "процент по вклад", "проценты по вклад", "вклад", "доход от аренды",
    "сдача в аренду", "роялти", "инвестдоход", "брокер", "иис",
)

PASSIVE_COMBAT_KW = ("боев", "ветеран", "едв", "вбд")
PASSIVE_HOUSING_KW = ("найм", "наём", "поднаем", "поднаём")

PASSIVE_CAT_LABELS = {
    "pension": "Военная пенсия",
    "combat": "Выплаты за боевые (ЕДВ)",
    "housing": "Компенсация за найм жилья",
    "invest": "Инвестиции и ценные бумаги",
}

PENSION_NOTE_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*–•]\s+" + P + r"\d+[.)]\s+)?(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*\+?\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)

MOV_INLINE_OP_RE = re.compile(
    r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*([+\-])\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\s*" + _alt([r"руб\.?", r"р\.?", "₽"]) + r"\s*[-–:]?\s*(.*)$",
    flags=re.IGNORECASE,
)

MOV_SUB_OP_RE = re.compile(
    r"^[-*–•]\s*([+\-])\s*"
    + "(" + _alt([r"\d{1,3}(?:[ \u00a0]\d{3})+", r"\d+"]) + r")(?:[.,](\d{1,2}))?\s*" + _alt([r"руб\.?", r"р\.?", "₽"]) + r"\s*[-–:]?\s*(.*)$",
    flags=re.IGNORECASE,
)


def _parse_ru_float_parts(int_s: str, frac_s: Optional[str]) -> float:
    ip = (int_s or "0").replace(" ", "").replace("\u00a0", "")
    fp = (frac_s or "").strip()
    return round(float(f"{ip}.{fp}" if fp else ip), 2)




def _collect_monthly_control_files(vindex: FullVaultIndex) -> list[Path]:
    seen: set[Path] = set()
    files: list[Path] = []
    ctrl_p = vindex.find_note("Ежемесячный контроль движения средств")
    if ctrl_p and ctrl_p.exists():
        raw_c = ctrl_p.read_text(encoding="utf-8-sig", errors="ignore")
        for m in re.finditer(r"\[\[([^\]]+)\]\]", raw_c):
            target = m.group(1).split(P, 1)[0].split("#", 1)[0].strip()
            if not target or target.lower() == "финансовый учет":
                continue
            p = vindex.find_note(target)
            if p and p.exists():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    files.append(p)
    for _, p in getattr(vindex, 'regular_notes', []):
        low_s = p.stem.lower()
        if "движение финансов" in low_s or low_s.startswith("расходы в "):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)
    return files






EXPENSE_FACT_VERBS_V3_RE = re.compile(
    _alt([
        r"потрач\w*", r"потратил\w*", r"купил\w*", r"куплен\w*", r"закупил\w*",
        r"оплатил\w*", r"оплачен\w*", r"заплатил\w*", r"заправил\w*", r"отдал\w*",
        r"передал\w*", r"внес\w*", r"внёс\w*", r"скинул\w*", r"выдал\w*",
        r"перевел\w*", r"перевёл\w*", r"списал\w*", r"вышл[оа]\s+на", r"обошл\w*", r"чек\s+на",
    ]) + r"\s+[^0-9\r\n;]{0,110}?(\d[\d\s\u00a0]{0,10}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)

INCOME_FACT_VERBS_V3_RE = re.compile(
    _alt([
        r"получил\w*", r"поступил\w*", r"зачислил\w*", r"выплатил\w*",
        r"пришл[оаи]\s+[^0-9\r\n;]{0,35}", r"доход\s+", r"вернул\w*", r"возврат\s+",
    ]) + r"\s*[^0-9\r\n;]{0,110}?(\d[\d\s\u00a0]{0,10}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.?", "₽"]),
    flags=re.IGNORECASE,
)

PLAN_OR_ESTIMATE_V3_RE = re.compile(
    _alt([
        r"не\s+удалось", r"не\s+выдал", r"отложен", r"отказал", r"завтра", r"запланировал", r"план\w*",
        r"нужно\s+", r"надо\s+", r"требуется\s+", r"примерно\s+", r"около\s+\d", r"ориентировоч",
        r"стоимостью\s+около", r"цель\s+", r"хочу\s+", r"прогноз", r"должен\s+", r"если\s+",
        r"порог\s+", r"лимит\s+", r"выручк", r"прибыл", r"бюджет\s+на",
    ]),
    flags=re.IGNORECASE,
)






def _collect_extra_day_ops_from_salary_and_pension(vindex: FullVaultIndex, target_day: date) -> list[dict[str, Any]]:
    day_s = target_day.strftime("%d.%m.%Y")
    out: list[dict[str, Any]] = []

    sal_p = vindex.find_note("Зарплата на ПЗГО")
    if sal_p and sal_p.exists():
        for ln in sal_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if day_s not in ln or "получено за период" in ln.lower():
                continue
            m = ACTIVE_SALARY_PAY_RE.match(ln)
            if not m:
                continue
            amt = _parse_ru_float_parts(m.group(1), m.group(2))
            if amt > 0:
                out.append({
                    "amount_rub": amt, "amount_int": round(amt), "is_income": True,
                    "tx_type": "income_active", "category_note": "Зарплата и активный доход",
                    "category_ledger": "Зарплата и активный доход",
                    "description": clean_for_telegram(ln, max_len=180),
                })

    pen_p = vindex.find_note("пенсион")
    if pen_p and pen_p.exists():
        for ln in pen_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if day_s not in ln:
                continue
            m = PENSION_NOTE_LINE_RE.match(ln.strip())
            if not m:
                continue
            amt = _parse_ru_float_parts(m.group(2), m.group(3))
            if amt > 0:
                out.append({
                    "amount_rub": amt, "amount_int": round(amt), "is_income": True,
                    "tx_type": "income_passive", "category_note": "Военная пенсия",
                    "category_ledger": "Военная пенсия",
                    "description": "Военная пенсия (пенсион.md)",
                })
    return out






def render_full_day_finances(cfg: Config, vindex: FullVaultIndex, today: date) -> str:
    sync_missing_diary_expenses_to_month_note(cfg, vindex, today)
    today_s = today.strftime(cfg.date_format)
    today_iso = today.strftime("%Y-%m-%d")

    items: list[tuple[bool, float, str]] = []

    def _add_unique(is_inc: bool, amt: float, desc: str) -> None:
        if amt <= 0:
            return
        for ex_inc, ex_amt, _ in items:
            if ex_inc == is_inc and abs(ex_amt - amt) < 1.5:
                return
        items.append((is_inc, round(amt, 2), desc))

    p_mov = _find_month_movement_note(vindex, today.year, today.month)
    if p_mov and p_mov.exists():
        in_d = False
        for ln in p_mov.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            st = ln.strip()
            m_h = re.match(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?(.*)$", st)
            if m_h:
                in_d = (m_h.group(1) == today_s)
                rest = m_h.group(2).strip()
                if in_d and rest:
                    is_i, v_a = _parse_op_sign_amount(rest)
                    _add_unique(is_i, v_a, clean_for_telegram(rest, max_len=140))
                continue
            if in_d:
                if not st or st.startswith(("📊", "📅", "🏆", "#")):
                    in_d = False
                    continue
                is_i, v_a = _parse_op_sign_amount(st)
                _desc_clean = re.sub(r"^[+\-]?\s*\d[\d\s\u00a0]{0,10}(?:[.,]\d{1,2})?\s*" + _alt([r"руб\.?", r"р\.?", "₽"]) + r"\s*[-–:]?\s*", "", _normalize_op_body(st), flags=re.IGNORECASE).strip()
                _add_unique(is_i, v_a, clean_for_telegram(_desc_clean or _normalize_op_body(st), max_len=140))

    if LEDGER_PATH.exists():
        try:
            ld = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
            for t in (ld.get("transactions") or []) if isinstance(ld, dict) else []:
                if not isinstance(t, dict) or str(t.get("date_iso") or "") != today_iso:
                    continue
                d_txt = str(t.get("description") or t.get("category") or "")
                if "автоучет" in d_txt.lower() or "автоучёт" in d_txt.lower():
                    continue
                is_i = str(t.get("tx_type") or "").startswith("income")
                amt = abs(float(t.get("amount_rub") or t.get("amount") or 0.0))
                _add_unique(is_i, amt, clean_for_telegram(f"{t.get('category', '')}: {d_txt}", max_len=140))
        except Exception:
            pass

    inc_sum = round(sum(a for inc, a, _ in items if inc), 2)
    exp_sum = round(sum(a for inc, a, _ in items if not inc), 2)
    bal = round(inc_sum - exp_sum, 2)
    bsgn = "+" if bal >= 0 else "-"

    lines = [
        f"📅 Финансы за день ({today_s})",
        f"• Поступления: +{_fmt_salary_amount_ru(inc_sum)}",
        f"• Траты: -{_fmt_salary_amount_ru(exp_sum)}",
        f"• Баланс дня: {bsgn}{_fmt_salary_amount_ru(abs(bal))} (операций: {len(items)})",
        "",
    ]
    if items:
        lines.append("Все движения за день:")
        for is_i, amt, desc in items:
            sgn = "+" if is_i else "-"
            lines.append(f"  – {sgn}{_fmt_salary_amount_ru(amt)} ({desc})")
    else:
        lines.append("Движений денежных средств за сегодня пока не зафиксировано.")
    return "\n".join(lines)[:3850]

# ==============================================================================
# FIN_UNIFIED_PERIODS_V414
# - Единый достоверный расчет для всех 4 кнопок: День / Неделя / Месяц / Год
# - Защита от ложных срабатываний на задачах контроля (🟥 К, ⏸️, или возврат)
# - Безопасная совместимость с finance_engine.py (без KeyError: 'Прочее')
# - Уточненный пассивный доход (без дублей пенсии в одном месяце + заголовок Итоги)
# ==============================================================================

CONTROL_OR_NON_FACT_LINE_RE = re.compile(
    _alt([
        r"^[ \t]*(?:[-*–•]\s*)?" + _alt(["🟥", "⏸️?", "🟡", "🟢", "🔴", "📋", "✅", "⚠️"]),
        r"\*\(\s*" + _alt(["ход", "из", "условие", r"не\s+выполнено"]),
        r"\bили\s+возврат\b",
        r"\bв\s+ожидании\b",
        r"\bпопытались\b",
        r"\bдолжна\s+поступить\b",
        r"\bк\s+возврату\b",
    ]),
    flags=re.IGNORECASE,
)

PASSIVE_HOUSING_V2_KW = (
    "найм", "наём", "поднаем", "поднаём", "за жилье", "за жильё", "на жилье", "на жильё",
    "компенсация жилья", "компенсация за жиль", "компенсация за аренду",
)
PASSIVE_COMBAT_V2_KW = (
    "боев", "ветеран", "едв", "вбд", "ветерану", "боевые", "боевых",
)


def _classify_true_passive_category(desc: str, from_pension_note: bool = False) -> Optional[str]:
    low = (desc or "").lower()
    if any(ex in low for ex in PASSIVE_EXCLUDE_KW):
        return None
    if from_pension_note:
        return "pension"
    if any(k in low for k in PASSIVE_HOUSING_V2_KW):
        return "housing"
    if "компенсац" in low and any(w in low for w in ("жиль", "квартир", "аренд", "прожив", "найм", "наём")):
        return "housing"
    if any(k in low for k in PASSIVE_COMBAT_V2_KW):
        return "combat"
    if "пенси" in low:
        return "pension"
    if any(k in low for k in PASSIVE_INVEST_KW):
        return "invest"
    return None


def _classify_fin_category(desc: str, is_income: bool) -> tuple[str, str]:
    low = (desc or "").lower()
    if is_income:
        if any(w in low for w in ("возврат", "вернул", "останин", "долг", "кэшбэк", "кешбэк")):
            return "Прочее движение средств", "transfer"
        p_cat = _classify_true_passive_category(desc, from_pension_note=False)
        if p_cat:
            return PASSIVE_CAT_LABELS[p_cat], "income_passive"
        return "Зарплата и активный доход", "income_active"
    if any(w in low for w in ("бензин", "азс", "аи-95", "аи-92", "машин", "шиномонтаж", "мойк", "автосервис", "стойк", "масло двс", "такси")):
        return "[[машина]]", "expense_base"
    if any(w in low for w in ("жкх", "свет", "электр", "газ", "печк", "дом", "тарас", "связь", "интернет", "соль", "дрова", "инструмент", "паял", "кислот", "комплектующ")):
        return "Дом и ЖКХ", "expense_base"
    if any(w in low for w in ("аптек", "лекар", "врач", "стомат", "зуб", "анализ", "здоров")):
        return "Здоровье", "expense_base"
    if any(w in low for w in ("кино", "кафе", "ресторан", "книг", "блокнот", "подписк", "обучен", "подарок")):
        return "Развлечения и саморазвитие", "expense_wants"
    return "Повседневные траты", "expense_base"




_PHANTOM_PLAN_TG_V72B = re.compile(
    _alt([
        r"mit-\d+", r"y\d{2}-\d{2}", r"защищенн\w*\s+wig", r"wig-слот",
        r"утвердить\s+ежемесячную\s+норму", r"норму\s+пополнения\s+резерва",
        r"из\s+неприкосновенной\s+военной\s+пенсии", r"woop:",
    ]),
    flags=re.IGNORECASE,
)


def _extract_factual_fin_ops_from_diary(raw_day: str) -> list[dict[str, Any]]:
    try:
        from bricks.core_domain import strip_day_plan_section
        cleaned = strip_day_plan_section(raw_day or "")
    except Exception:
        cleaned = raw_day or ""
    cleaned = re.sub(
        r"<!--\s*" + _alt(["OPERATOR_COACH", "GOAL_CASCADE"]) + r"_START\s*-->[\s\S]*?<!--\s*"
        + _alt(["OPERATOR_COACH", "GOAL_CASCADE"]) + r"_END\s*-->",
        "",
        cleaned,
    )
    ops: list[dict[str, Any]] = []
    skip_block = False
    for ln in cleaned.splitlines():
        if CONTROL_OR_NON_FACT_LINE_RE.search(ln) or _PHANTOM_PLAN_TG_V72B.search(ln):
            continue
        st = ln.strip()
        if not st:
            continue
        if st.startswith("#"):
            hdr_l = st.lstrip("#").strip().lower()
            skip_block = any(k in hdr_l for k in SKIP_SECTION_TITLES)
            continue
        if skip_block and (st == "---" or (st.startswith("**") and st.endswith(":"))):
            skip_block = False
            continue
        if skip_block:
            continue
        if re.match(r"^[-*–•]\s*\[[ xX/\-~]\]", st) or st.startswith(("На [[неделя", "<!--", "🧭", "– обновлено:")):
            continue
        if not re.search(r"\d\s*" + _alt([r"руб\.?", r"р\.?", "₽"]), st, flags=re.IGNORECASE):
            continue

        for clause in [c.strip() for c in st.split(";") if c.strip()]:
            if not re.search(r"\d\s*" + _alt([r"руб\.?", r"р\.?", "₽"]), clause, flags=re.IGNORECASE):
                continue
            if PLAN_OR_ESTIMATE_V3_RE.search(clause):
                continue

            is_income = False
            amt_val = 0.0
            m_inc = INCOME_FACT_VERBS_V3_RE.search(clause)
            m_exp = EXPENSE_FACT_VERBS_V3_RE.search(clause)
            if m_exp and (not m_inc or m_exp.start() <= m_inc.start()):
                amt_val = float(m_exp.group(1).replace(" ", "").replace("\u00a0", "").replace(",", "."))
                is_income = False
            elif m_inc:
                amt_val = float(m_inc.group(1).replace(" ", "").replace("\u00a0", "").replace(",", "."))
                is_income = True
            else:
                if any(w in clause.lower() for w in ("пятерочк", "магнит", "магазин", "азс", "аптек", "кафе", "продукт", "заправк", "оплат", "покупк", "приобрет", "чек")):
                    m_pr = EXPENSE_PREP_RE.search(clause)
                    if m_pr:
                        amt_val = float(m_pr.group(1).replace(" ", "").replace("\u00a0", "").replace(",", "."))
                        is_income = False
            if amt_val <= 0 or amt_val > 5000000:
                continue

            cat_note, tx_type = _classify_fin_category(clause, is_income=is_income)
            clean_desc = re.sub(r"^[-*–•]\s*", "", clause).strip()
            ops.append({
                "amount_rub": round(amt_val, 2),
                "amount_int": round(amt_val),
                "is_income": is_income,
                "tx_type": tx_type,
                "category_note": cat_note,
                "category_ledger": "Транспорт" if cat_note == "[[машина]]" else cat_note,
                "description": clean_desc,
            })
    return ops


def _is_true_pension_amount(amt: float) -> bool:
    return amt >= 25000.0


def collect_true_passive_income_records(vindex: FullVaultIndex) -> list[dict[str, Any]]:
    raw_recs: list[dict[str, Any]] = []

    pen_p = vindex.find_note("пенсион")
    if pen_p and pen_p.exists():
        for ln in pen_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            m = PENSION_NOTE_LINE_RE.match(ln.strip())
            if not m:
                continue
            dt_v = _parse_ru_date_safe(m.group(1))
            if not dt_v:
                continue
            amt = _parse_ru_float_parts(m.group(2), m.group(3))
            if amt <= 0:
                continue
            raw_recs.append({
                "date": dt_v, "date_str": m.group(1), "year": dt_v.year, "month": dt_v.month,
                "cat": "pension", "amount": amt, "source": "пенсион.md",
                "desc": "Военная пенсия", "priority": 3,
            })

    for mp in _collect_monthly_control_files(vindex):
        try:
            lines = mp.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        except Exception:
            continue
        cur_dt: Optional[date] = None
        cur_d_str = ""
        for ln in lines:
            st = ln.strip()
            if not st:
                continue
            if st.startswith(("📊", "📅", "🏆", "#")):
                cur_dt = None
                continue
            m_hdr = re.match(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*$", st)
            if m_hdr:
                cur_dt = _parse_ru_date_safe(m_hdr.group(1))
                cur_d_str = m_hdr.group(1)
                continue
            m_in = MOV_INLINE_OP_RE.match(st)
            if m_in:
                dt_v = _parse_ru_date_safe(m_in.group(1))
                cur_dt = dt_v
                cur_d_str = m_in.group(1)
                if not dt_v or m_in.group(2) != "+":
                    continue
                amt = _parse_ru_float_parts(m_in.group(3), m_in.group(4))
                desc = m_in.group(5).strip()
                cat = _classify_true_passive_category(desc, from_pension_note=False)
                if cat and amt > 0:
                    if cat == "pension" and not _is_true_pension_amount(amt):
                        if 4000.0 <= amt <= 5600.0:
                            cat = "combat"
                        elif 800.0 <= amt <= 1600.0:
                            cat = "housing"
                        else:
                            continue
                    raw_recs.append({
                        "date": dt_v, "date_str": cur_d_str, "year": dt_v.year, "month": dt_v.month,
                        "cat": cat, "amount": amt, "source": mp.stem,
                        "desc": clean_for_telegram(desc, max_len=110), "priority": 2 if (amt % 1 != 0) else 1,
                    })
                continue
            if cur_dt is not None:
                m_sub = MOV_SUB_OP_RE.match(st)
                if m_sub and m_sub.group(1) == "+":
                    amt = _parse_ru_float_parts(m_sub.group(2), m_sub.group(3))
                    desc = m_sub.group(4).strip()
                    cat = _classify_true_passive_category(desc, from_pension_note=False)
                    if cat and amt > 0:
                        if cat == "pension" and not _is_true_pension_amount(amt):
                            if 4000.0 <= amt <= 5600.0:
                                cat = "combat"
                            elif 800.0 <= amt <= 1600.0:
                                cat = "housing"
                            else:
                                continue
                        raw_recs.append({
                            "date": cur_dt, "date_str": cur_d_str, "year": cur_dt.year, "month": cur_dt.month,
                            "cat": cat, "amount": amt, "source": mp.stem,
                            "desc": clean_for_telegram(desc, max_len=110), "priority": 2 if (amt % 1 != 0) else 1,
                        })

    raw_recs.sort(key=lambda r: (-int(r["priority"]), r["date"]))
    deduped: list[dict[str, Any]] = []
    for r in raw_recs:
        is_dup = False
        for ex in deduped:
            if ex["cat"] == r["cat"] and ex["year"] == r["year"] and ex["month"] == r["month"]:
                if r["cat"] == "pension":
                    is_dup = True
                    break
                if ex["date"] == r["date"] and abs(ex["amount"] - r["amount"]) <= 5.0:
                    is_dup = True
                    break
                if r["cat"] in ("combat", "housing") and abs(ex["amount"] - r["amount"]) <= 15.0:
                    is_dup = True
                    break
        if not is_dup:
            deduped.append(r)

    deduped.sort(key=lambda r: r["date"], reverse=True)
    return deduped




def _collect_all_cashflow_ops_for_range(cfg: Config, vindex: FullVaultIndex, start_d: date, end_d: date) -> list[dict[str, Any]]:
    if start_d <= end_d:
        sync_missing_diary_expenses_to_month_note(cfg, vindex, end_d)

    ops: list[dict[str, Any]] = []

    def _add_op(dt_v: date, is_inc: bool, amt: float, cat: str, desc: str, tx_type: str = "") -> None:
        if dt_v < start_d or dt_v > end_d or amt <= 0:
            return
        low_d = (desc or '').lower()
        if "автоучет" in low_d or "автоучёт" in low_d:
            return
        if CONTROL_OR_NON_FACT_LINE_RE.search(desc or ''):
            return
        for ex in ops:
            if ex["date"] == dt_v and ex["is_inc"] == is_inc and abs(ex["amount"] - amt) < 1.5:
                return
        ops.append({
            "date": dt_v, "date_str": dt_v.strftime("%d.%m.%Y"),
            "is_inc": is_inc, "amount": round(amt, 2),
            "cat": clean_for_telegram(cat or "Прочее", max_len=40),
            "desc": clean_for_telegram(desc or "", max_len=130),
            "tx_type": tx_type,
        })

    ym_pairs: list[tuple[int, int]] = []
    y_c, m_c = start_d.year, start_d.month
    while (y_c, m_c) <= (end_d.year, end_d.month):
        ym_pairs.append((y_c, m_c))
        if m_c == 12:
            y_c, m_c = y_c + 1, 1
        else:
            m_c += 1

    for y_i, m_i in ym_pairs:
        p_mov = _find_month_movement_note(vindex, y_i, m_i)
        if not p_mov or not p_mov.exists():
            continue
        cur_dt: Optional[date] = None
        for ln in p_mov.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            st = ln.strip()
            if not st:
                continue
            if st.startswith(("📊", "📅", "🏆", "#")):
                cur_dt = None
                continue
            m_hdr = re.match(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s*$", st)
            if m_hdr:
                cur_dt = _parse_ru_date_safe(m_hdr.group(1))
                continue
            m_in = MOV_INLINE_OP_RE.match(st)
            if m_in:
                dt_v = _parse_ru_date_safe(m_in.group(1))
                cur_dt = dt_v
                if dt_v:
                    is_i = (m_in.group(2) == "+")
                    amt = _parse_ru_float_parts(m_in.group(3), m_in.group(4))
                    rest = m_in.group(5).strip()
                    cat_s, desc_s = (rest.split(":", 1) if ":" in rest else ("Прочее", rest))
                    _add_op(dt_v, is_i, amt, cat_s.strip(), desc_s.strip())
                continue
            if cur_dt is not None:
                m_sub = MOV_SUB_OP_RE.match(st)
                if m_sub:
                    is_i = (m_sub.group(1) == "+")
                    amt = _parse_ru_float_parts(m_sub.group(2), m_sub.group(3))
                    rest = m_sub.group(4).strip()
                    cat_s, desc_s = (rest.split(":", 1) if ":" in rest else ("Прочее", rest))
                    _add_op(cur_dt, is_i, amt, cat_s.strip(), desc_s.strip())

    if LEDGER_PATH.exists():
        try:
            ld = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
            for t in (ld.get("transactions") or []) if isinstance(ld, dict) else []:
                if not isinstance(t, dict):
                    continue
                d_iso = str(t.get("date_iso") or t.get("date") or "")[:10]
                if len(d_iso) != 10:
                    continue
                try:
                    dt_v = datetime.strptime(d_iso, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if dt_v < start_d or dt_v > end_d:
                    continue
                tt = str(t.get("tx_type") or "")
                is_i = tt.startswith("income") or (tt == "transfer" and "возврат" in str(t.get("description") or "").lower())
                amt = abs(float(t.get("amount_rub") or t.get("amount") or 0.0))
                _add_op(dt_v, is_i, amt, str(t.get("category") or "Прочее"), str(t.get("description") or ""), tt)
        except Exception:
            pass

    ops.sort(key=lambda x: (x["date"], x["is_inc"], x["amount"]), reverse=True)
    return ops


# FIN_FULL_OPS_LIST_V415: полный вывод операций с 1-го числа месяца/понедельника недели без обрезки ops[:12]
def _norm_cat_title(cat: str) -> str:
    s = clean_for_telegram(cat or "Прочее", max_len=40).strip()
    if not s:
        return "Прочее"
    if s.lower() == "машина":
        return "Машина"
    if s[0].isalpha() and s[0].islower():
        return s[0].upper() + s[1:]
    return s
# ==============================================================================
# CONSOLIDATED_MENU_AND_SSOT_WIRING_V82 (0 обёрток _ORIG_*)
# ==============================================================================
BTN_FIN_INTAKE = "🧾 Чеки / Выписка"
BTN_FIN_HITL = "⚖️ Сверка (HITL)"
BTN_HITL_REPLACE = "✅ Заменить оценку чеком"
BTN_HITL_KEEP = "➕ Оставить обе операции"
BTN_HITL_DROP = "🗑️ Пропустить сверку"

CATEGORY_KEYBOARDS["fin_hitl"] = {
    "title": "⚖️ Сверка спорных чеков и выписок (HITL):",
    "placeholder": "Выберите действие по спорному чеку",
    "rows": [[BTN_HITL_REPLACE], [BTN_HITL_KEEP, BTN_HITL_DROP], [BACK_BUTTON]],
}
CATEGORY_KEYBOARDS["fin"]["rows"] = [
    ["💳 Финансы ↔ Задачи"],
    ["💼 Активный доход", "🛡️ Пассивный доход"],
    ["📑 Долговые обязательства", "⚖️ Данные ФССП"],
    ["📅 Финансы: День", "📆 Финансы: Неделя"],
    ["🗓️ Финансы: Месяц", "📊 Финансы: Год"],
    [BTN_FIN_INTAKE, BTN_FIN_HITL],
    [BACK_BUTTON],
]
CATEGORY_KEYBOARDS["goals"]["rows"] = [
    ["🚀 План дня и Резервы"],
    ["📋 На контроле", "📅 Задачи дня"],
    ["📆 План недели", "🗓️ План месяца"],
    ["📅 План на год (2027)", "🎯 Цели на 55 лет"],
    ["🧭 Каскад целей", "🔭 Цели 70 / 90 лет"],
    ["Рабочий ритм", BACK_BUTTON],
]
STATIC_PARENTS["fin_hitl"] = "fin"
STATIC_PARENTS["fin_intake"] = "fin"

BUTTON_TO_CMD.update({
    BTN_FIN_INTAKE: "/menu fin_intake",
    BTN_FIN_HITL: "/menu fin_hitl",
    BTN_HITL_REPLACE: "/menu hitl_replace",
    BTN_HITL_KEEP: "/menu hitl_keep",
    BTN_HITL_DROP: "/menu hitl_drop",
    "📆 Финансы: Неделя": "/obs_view fin_week",
    "🗓️ Финансы: Месяц": "/obs_view fin_month",
    "📊 Финансы: Год": "/obs_view fin_year",
    "📊 Итоги года": "/obs_view fin_year",
    "🧭 Каскад целей": "/obs_view goal_cascade",
    "🔭 Цели 70 / 90 лет": "/obs_view goals_70_90",
    "🚀 План дня и Резервы": "/obs_view operator_efficiency",
    "💳 Финансы ↔ Задачи": "/obs_view fin_task_bridge",
    "Рабочий ритм": "/obs_view rhythm_view",
})

_DAY_TASKS_VIEW_KEYS_V66: set[str] = {"day_tasks", "today", "tasks_today", "daily_tasks", "chrono_day", "plan_day"}


def render_active_income_from_pzgo_salary(vindex: FullVaultIndex, today: date) -> str:
    from bricks.finance_ssot_engine import render_ssot_active_income
    return render_ssot_active_income(load_config(), vindex, today)


def render_passive_income_from_obsidian(cfg: Config, vindex: FullVaultIndex, today: date) -> str:
    from bricks.finance_ssot_engine import render_ssot_passive_income
    return render_ssot_passive_income(cfg, vindex, today)


def render_period_finances(cfg: Config, vindex: FullVaultIndex, period: str, today: date) -> str:
    from bricks.finance_ssot_engine import render_ssot_period_cashflow
    return render_ssot_period_cashflow(cfg, vindex, period, today)


def sync_missing_diary_expenses_to_month_note(cfg: Config, vindex: FullVaultIndex, target_day: date) -> list[str]:
    from bricks.finance_ssot_engine import run_full_system_finance_audit
    res = run_full_system_finance_audit(cfg, vindex, apply=True, ref_today=target_day)
    return list(res.get("recovered_samples") or [])

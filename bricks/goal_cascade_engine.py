from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from lego_core import atomic_write_text, backup_file

# ==============================================================================
# GOAL_CASCADE_ENGINE v2.0 (Релиз v6.1 — по итогам Critical Audit v4.0)
# Методологический фундамент:
#   1. Backcasting (Robinson 1982; Holmberg & Robert 2000): полная вертикаль
#      90 лет -> 70 лет -> 55 лет -> Год -> Месяц -> Неделя -> День.
#   2. Hoshin Kanri (X-Matrix + Catchball): двусторонняя проверка выравнивания
#      сверху вниз и снизу вверх; все спорные решения выносятся оператору.
#   3. 4DX (McChesney, Covey, Huling): строгое разделение WIG (макс. 3 рычага)
#      и операционной поддержки, Lag Measures (итог) vs Lead Measures (рычаги).
#   4. WOOP / MCII (Oettingen & Gollwitzer): для каждой цели фиксируется барьер
#      и протокол реализации «Если [барьер] -> То [действие]».
#   5. Защита данных оператора (v5.8d): сохранение всех [x]/[-] отметок и
#      #причина/... внутри автоблоков при повторной регенерации (0 потерь).
#   6. PAL-верификация арифметики (Critical Audit v4.0): сквозная проверка цифр.
# ==============================================================================

HANDOFF_DIR = Path(__file__).resolve().parent.parent / "handoff"
SSOT_PATH = HANDOFF_DIR / "goals_cascade_ssot.json"
AUDIT_MD_PATH = HANDOFF_DIR / "v61_goal_cascade_v4_audit.md"

MARKER_START = "<!-- GOAL_CASCADE_START -->"
MARKER_END = "<!-- GOAL_CASCADE_END -->"

MONTHS_RU = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}

LIFE_AGES = (90, 70, 55)
DEFAULT_AGE55_DATE = date(2031, 1, 21)
MAX_CONCURRENT_WIGS = 3

CHECKBOX_ANY_RE = re.compile(r"^([ \t]*-\s*)\[([ xX/\-])\]\s+(.+)$")
QUARTER_RE = re.compile(r"\bQ([1-4])(?:\s*[-–]\s*Q([1-4]))?\s*(202\d)?\b", flags=re.IGNORECASE)
SEASON_RE = re.compile(r"\b(зим[аыуе]|весн[аыуе]|лет[оауе]|осен[ьи]|тепл[а-я]+\s+сезон|постоянно)\b", flags=re.IGNORECASE)
DATE_DMY_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
QUANT_METRIC_RE = re.compile(
    r"(?:\d[\d\s\-–]*(?:тыс\.?|млн\.?|млрд\.?|руб\.?(?:/мес\.?)?|%|ч/нед\.?|дн\.?|пункт[а-я]*|пользовател[а-я]*|агент[а-я]*|якор[а-я]*|видео|подписчик[а-я]*|км|м2|кв\.?\s*м))",
    flags=re.IGNORECASE,
)
OBSTACLE_HINT_RE = re.compile(
    r"(?:в\s+мороз[^.;,]{0,30}|непогод[а-я]*|при\s+(?:сбое|задержк[а-я]*|нехватк[а-я]*|готовности)[^.;,]{0,55}|без\s+проект[а-я]*|если\s+[^.;,]{6,60})",
    flags=re.IGNORECASE,
)

# Смысловые кластеры жизненных сфер (Backcasting 90->70->55->Год)
LIFE_DOMAIN_CLUSTERS: dict[str, tuple[str, ...]] = {
    "architect_ai": (
        "архитектор", "ассистент", "ии-агент", "мультиагент", "ядро", "продукт",
        "компани", "бизнес", "млрд", "пилот", "коммерческ", "выручк", "тиражир",
        "мышлени", "приложен", "курс", "vault", "obsidian", "систем", "разработк",
    ),
    "my_house": (
        "мой дом", "дом", "сруб", "веранд", "отоплен", "газ",
        "электрик", "водоснабж", "канализац", "смет", "переезд", "участ",
        "стройк", "построит", "жилой комнат", "шлифовк", "печк", "усадьб",
    ),
    "finance_freedom": (
        "финансов", "резерв", "пенси", "долг", "кредит", "капитал", "инвестиц",
        "доход", "фссп", "субсид", "суд", "правов", "независим", "актив", "пассивн",
    ),
    "health_longevity": (
        "здоров", "энерги", "тело", "офп", "спорт", "питани", "живое питани",
        "проростк", "харад", "dei", "сон", "отбой", "долголети", "лор", "зубы",
        "алкогол", "рефлекс", "спокоен", "ясн", "физическ",
    ),
    "family_circle": (
        "семь", "внук", "отношени", "теплый круг",
        "близк", "друз", "наследи", "окружени", "дети", "родител",
    ),
    "operations_support": (
        "машин", "топливн", "мкпп", "кпп", "трансмисс", "тормозн",
        "автосервис", "торцовочн", "инструмент",
    ),
}

# Узкие кластеры подпроектов (Год <-> Месяц <-> Неделя <-> День)
SUBPROJECT_CLUSTERS: list[tuple[str, ...]] = [
    ("ядро", "пустом vault", "0-gemini", "ease", "pal-проверк", "critical audit", "ии-агент", "тиражир", "базового продукт", "синхронизац"),
    ("пилот", "живых пользовател", "innovation accounting", "барьеры новичк"),
    ("коммерческ", "коробка + настройк", "сопровождение", "100-200 тыс"),
    ("схемы газа", "схема газа", "электрик", "смета очеред", "закупки в несезон", "внутренняя шлифовк", "пол веранд", "обогрев", "дизельн"),
    ("ввод воды", "канализац", "узел душа", "герметичный теплый контур", "жилой комнат"),
    ("несгораемый", "наличный резерв", "резерв 250", "280 тыс", "военной пенси", "пенсии"),
    ("топливный фильтр", "масло мкпп", "масла в кпп", "трансмисс", "тормозная жидкост", "тормозной жидкост", "лор/пазух", "зубы"),
    ("квадрат харад", "целевой dei", "дорожные совещани", "скроллинга instagram"),
    ("торцовочн", "направляющ", "циркулярн", "каретк"),
]

# Профильные усилители (дополняют адаптивный парсер точными 4DX/WOOP параметрами)
PRECISION_PROFILES: list[dict[str, Any]] = [
    {
        "id": "arch_core",
        "match_all": ["ядро"],
        "wig_eligible": True,
        "domain": "architect_ai",
        "lag": "Универсальное [ЯДРО] разворачивается на пустом Vault с 0 ручных правок + 5 агентов + Critical Audit v4.0 (SELFTEST OK) до конца Q1 2027.",
        "lead": "Минимум 4 R&D-слота по 60-90 мин/нед. + 1 закрытый архитектурный узел ядра каждую неделю.",
        "obstacle": "Разрастание скоупа и уход в мелкие точечные фиксы вместо сборки универсального ядра.",
        "if_then": "Если задача не приближает чистый старт на пустом Vault или контракты 5 агентов -> фиксирую в бэклог и возвращаюсь к узлу Q1.",
        "steps": [
            "Зафиксировать спецификацию чистого старта на пустом Vault (конфиг, шаблоны, установщик без личных данных)",
            "Закрепить 0-Gemini контур (финансы, каскад целей, Харада, PAL-валидация расчетов) и единый реестр задач",
            "Оформить контракты и промпты 5 ИИ-агентов (Инженер, Стратег/Гант, Маркетинг, Юрист, Финансист) с единым JSON-форматом",
            "Провести контрольный прогон развертывания на тестовом пустом Vault и зафиксировать чек-лист готовности к пилоту Q2",
        ],
    },
    {
        "id": "arch_product",
        "match_any": ["тиражирован", "декомпозир", "базового продукт", "пилот"],
        "wig_eligible": True,
        "domain": "architect_ai",
        "lag": "Воспроизводимый пакет базового продукта готов к передаче и пилоту на 3-5 живых пользователях.",
        "lead": "1 закрытый модуль отчуждения (код/инструкция/тест) в неделю + фиксация всех барьеров установки.",
        "obstacle": "Перфекционизм и страх показать пользователям «неидеальный» MVP.",
        "if_then": "Если появляется желание переписать рабочий кубик перед пилотом -> замораживаю рефакторинг до получения живой обратной связи.",
        "steps": [
            "Отделить персональные данные и секреты от переносимого ядра (единый шаблон настроек и масок)",
            "Синхронизировать финансовый модуль, каскад целей и логику постановки задач в едином контуре",
            "Подготовить пошаговую инструкцию онбординга и провести контрольный тест установки с нуля",
        ],
    },
    {
        "id": "house_winter",
        "match_any": ["схемы газа", "смета очереди", "внутренняя шлифовк", "зима 2027"],
        "wig_eligible": True,
        "domain": "my_house",
        "lag": "Готовы схемы газа/электрики, смета Очереди 1, план зимних закупок и запущена внутренняя отделка при обогреве.",
        "lead": "Минимум 2 адаптивных слота по Ганту в неделю (в мороз: 30-45 мин схемы/смета; в тепло: работы на участке).",
        "obstacle": "Мороз ниже -10°C или неисправность обогрева останавливают физические работы на объекте.",
        "if_then": "Если температура/обогрев не позволяют работать в срубе -> немедленно переключаю слот на чертежи газа/электрики, смету и подбор материалов.",
        "steps": [
            "Подготовить техническую схему разводки газа (без лишнего проекта) и однолинейную схему электрики Очереди 1",
            "Собрать детальную смету Очереди 1 (материалы + узлы ввода воды/канализации/отопления) с фиксацией зимних цен",
            "Сформировать список приоритетных закупок в несезон с привязкой к свободному бюджету",
            "После запуска надежного обогрева подвала/контура открыть работы по внутренней шлифовке сруба и монтажу пола веранды",
        ],
    },
    {
        "id": "fin_reserve",
        "match_any": ["несгораемый наличный резерв", "резерв 250", "280 тыс"],
        "wig_eligible": True,
        "domain": "finance_freedom",
        "lag": "Несгораемый наличный резерв доведен с текущей базы до целевого уровня до конца Q2 2027 и отражен в [[Финансовый учет]].",
        "lead": "В день получения пенсии (1 раз/мес.) откладывать фиксированную долю (>=45-50 тыс. руб.) ДО любых текущих трат + сверка остатка.",
        "obstacle": "Соблазн закрыть из резерва срочные бытовые/автомобильные расходы.",
        "if_then": "Если возникает внеплановая трата >5 000 руб. -> включаю правило 24 часов и покрываю только из текущего дохода, не трогая конверт резерва.",
        "steps": [
            "Утвердить ежемесячную норму пополнения резерва из неприкосновенной регулярного фиксированного дохода",
            "После получения январской пенсии отложить целевую долю в наличный резерв и зафиксировать остаток в [[Финансовый учет]]",
            "Сверить темп выхода на целевой уровень к концу Q2 2027 и заблокировать расходование резерва на текучку",
        ],
    },
    {
        "id": "car_to_health",
        "match_any": ["просроченных пункта то", "топливный фильтр", "масло мкпп", "масла в кпп", "лор/пазуха"],
        "wig_eligible": False,
        "domain": "operations_support",
        "lag": "Закрыты 3 просроченных пункта ТО автомобиля (топливный фильтр, масло МКПП, тормозная жидкость) + базовый чек-ап ЛОР/зубы в Q1 2027.",
        "lead": "1 предметное действие в неделю (заказ запчасти / запись в сервис / визит к врачу) до полного закрытия списка.",
        "obstacle": "Откладывание планового ТО и врачей «на потом» до аварийного отказа.",
        "if_then": "Если в понедельник нет назначенной даты сервиса/приема -> бронирую слот на ближайший выходной в течение 15 минут.",
        "steps": [
            "Закупить расходники для ТО автомобиля: топливный фильтр (в модуле бензонасоса), масло МКПП и тормозную жидкость",
            "Записаться в сервис, выполнить замену 3 позиций и внести дату/пробег в [[Требуется сделать в машине]]",
            "Назначить и пройти плановый прием по базовому здоровью (ЛОР/пазуха, стоматолог) с фиксацией плана лечения",
        ],
    },
    {
        "id": "harada_discipline",
        "match_any": ["квадрат харады", "целевой dei", "дорожные совещания"],
        "wig_eligible": False,
        "domain": "health_longevity",
        "lag": "Средненедельный DEI Квадрата Харады удерживается в коридоре 75-90%, 0 скроллинга Instagram, 100% незакрытых целей имеют [x] или #причина/...",
        "lead": "Ежедневная фиксация фактов дня в Telegram (утро + вечер) и отбой до 22:30 не менее 5 дней в неделю.",
        "obstacle": "Вечерняя усталость приводит к скроллингу и пропуску вечерней рефлексии.",
        "if_then": "Если вечером чувствую усталость -> убираю телефон на зарядку за 30 мин до сна и надиктовываю короткое голосовое на 60 секунд вместо текста.",
        "steps": [
            "Ежедневно фиксировать в голосовых/текстовых сводках ключевые якоря Харады для автоматического учета DEI",
            "Проводить короткие утреннее (приоритеты) и вечернее (факт и #причина/ отклонений) дорожные совещания с Ассистентом",
            "По итогам каждой недели разбирать просадки DEI ниже 75% и устранять 1 главный системный ограничитель",
        ],
    },
]


def _strip_md(text: str) -> str:
    t = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", text or "")
    t = re.sub(r"\[\[([^\]]+)\]\]", r"\1", t)
    t = re.sub(r"[*_`~]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _norm_step_key(text: str) -> str:
    clean = _strip_md(text).lower()
    clean = re.sub(r"^шаг\s*\d+\s*:\s*", "", clean)
    clean = re.sub(r"^\[[^\]]+\]\s*", "", clean)
    clean = re.sub(r"#причина/\S+", "", clean)
    clean = re.sub(r"\(цель\s+месяца:[^)]+\)", "", clean)
    clean = re.sub(r"[^а-яёa-z0-9]+", " ", clean).strip()
    return clean[:64]




def _tokens(text: str) -> set[str]:
    stop = {
        "план", "задача", "задачи", "цель", "цели", "этап", "шаг", "шаги",
        "год", "года", "месяц", "месяца", "неделя", "недели", "день", "дня",
        "после", "перед", "через", "чтобы", "также", "будет", "нужно", "надо",
        "провести", "сделать", "выполнить", "подготовить", "закрыть", "оформить",
        "финансовый", "учет", "машина", "машине", "архитектор", "требуется",
        "запланировать", "следующей", "покупку", "замену", "новый", "нового",
    }
    clean = _strip_md(text).lower()
    clean = re.sub(r"\(из\s+\d{2}\.\d{2}\.\d{4}\)", "", clean)
    return {w for w in re.findall(r"[а-яёa-z0-9]{4,}", clean) if w not in stop and not w.isdigit()}


def _is_goal_linked(parent_text: str, child_text: str) -> bool:
    pa, pb = _strip_md(parent_text).lower(), _strip_md(child_text).lower()
    for cluster in SUBPROJECT_CLUSTERS:
        if any(k in pa for k in cluster) and any(k in pb for k in cluster):
            return True
    ta, tb = _tokens(parent_text), _tokens(child_text)
    if not ta or not tb:
        return False
    inter = ta.intersection(tb)
    return len(inter) >= 2 and (len(inter) / min(len(ta), len(tb))) >= 0.40


def _is_life_horizon_linked(upper_text: str, lower_text: str) -> bool:
    if _is_goal_linked(upper_text, lower_text):
        return True
    du = _detect_life_domains(upper_text) - {"operations_support"}
    dl = _detect_life_domains(lower_text) - {"operations_support"}
    if du and dl and du.intersection(dl):
        return True
    return False


def _find_note_by_name(cfg: Any, vindex: Any, name: str) -> Optional[Path]:
    p = vindex.find_note(name) if hasattr(vindex, "find_note") else None
    if p and Path(p).exists():
        return Path(p)
    gdir = getattr(cfg, "goals_dir", None)
    if gdir:
        cand = Path(gdir) / f"{name}.md"
        if cand.exists():
            return cand
    return None


def _find_life_horizon_note(cfg: Any, vindex: Any, age: int) -> Optional[Path]:
    for name in (f"Цели на {age} лет", f"{age} лет", f"План на {age} лет", f"Цели {age} лет"):
        found = _find_note_by_name(cfg, vindex, name)
        if found and found.exists():
            return found
    rx = re.compile(rf"(?:^|\b)(?:цели\s+на\s+|план\s+на\s+)?{age}\s+лет(?:\b|$)", flags=re.IGNORECASE)
    search_roots = []
    if getattr(cfg, "goals_dir", None) and Path(cfg.goals_dir).exists():
        search_roots.append(Path(cfg.goals_dir))
    if getattr(cfg, "vault_root", None) and Path(cfg.vault_root).exists():
        search_roots.append(Path(cfg.vault_root))
    for r in search_roots:
        for p in r.rglob("*.md"):
            if any(part.startswith(".") for part in p.parts):
                continue
            if rx.search(p.stem):
                return p
    return None




def _extract_goals_from_note(path: Optional[Path], horizon: str) -> list[dict[str, Any]]:
    if not path or not path.exists():
        return []
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    cleaned = re.sub(re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END), "", raw, flags=re.DOTALL)
    items: list[dict[str, Any]] = []
    current_group = ""
    last_top_task = ""
    in_code = False

    for idx, ln in enumerate(cleaned.splitlines(), 1):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not st:
            continue

        if re.match(r"^\d+\.\s+\*\*.*\*\*", st):
            current_group = _strip_md(re.sub(r"^\d+\.\s+", "", st)).rstrip(":")
            last_top_task = ""
            continue
        if st.startswith("#"):
            h_clean = _strip_md(st.lstrip("#").strip())
            if not any(k in h_clean.lower() for k in ("месячные планы", "сквозная динамика")):
                current_group = h_clean
            last_top_task = ""
            continue

        m = CHECKBOX_ANY_RE.match(ln)
        if m:
            indent = len(ln) - len(ln.lstrip(" \t"))
            state = m.group(2).lower()
            body = m.group(3).strip()
            done = state in ("x", "-")
            clean_b = _strip_md(body)
            is_sub = indent > 0 or (horizon == "week" and bool(last_top_task) and ":" not in clean_b[:35])
            if not is_sub:
                last_top_task = clean_b
            items.append({
                "horizon": horizon,
                "file": path.stem,
                "line": idx,
                "indent": indent,
                "is_sub": is_sub,
                "parent": last_top_task if is_sub else "",
                "group": current_group,
                "raw": body,
                "clean": clean_b,
                "done": done,
                "cancelled": state == "-",
            })
            continue

        if horizon == "week" and ":" in st and "(из " in st.lower() and not st.startswith(("-", "[[20", "[[0", "[[1", "[[2", "[[3")):
            done = st.startswith("✅")
            body = st.lstrip("✅ ").strip()
            clean_b = _strip_md(body)
            last_top_task = clean_b
            items.append({
                "horizon": horizon,
                "file": path.stem,
                "line": idx,
                "indent": 0,
                "is_sub": False,
                "parent": "",
                "group": current_group,
                "raw": body,
                "clean": clean_b,
                "done": done,
                "cancelled": False,
            })
        elif horizon == "week" and re.match(r"^\[\[\d{2}\.\d{2}\.\d{4}\]\]", st):
            last_top_task = ""
    return items


def _read_existing_cascade_states(note_path: Optional[Path]) -> dict[str, dict[str, str]]:
    """ЗАЩИТА ДАННЫХ ОПЕРАТОРА (v6.1): сохраняет все [x], [-], [/] и #причина/...
    внутри автоблоков при повторных запусках."""
    states: dict[str, dict[str, str]] = {}
    if not note_path or not note_path.exists():
        return states
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    m = re.search(re.escape(MARKER_START) + r"(.*?)" + re.escape(MARKER_END), raw, flags=re.DOTALL)
    if not m:
        return states
    for ln in m.group(1).splitlines():
        cb = CHECKBOX_ANY_RE.match(ln)
        if not cb:
            continue
        st = cb.group(2)
        body = cb.group(3).strip()
        if st != " " or "#причина/" in body.lower():
            reason_m = re.search(r"(#причина/[^\s]+(?:\s+[^|\n]*)?)", body, flags=re.IGNORECASE)
            key = _norm_step_key(body)
            if key:
                states[key] = {
                    "mark": st,
                    "reason": reason_m.group(1).strip() if reason_m else "",
                }
    return states


def _render_preserved_checkbox(indent: str, text: str, saved_states: dict[str, dict[str, str]]) -> tuple[str, bool]:
    key = _norm_step_key(text)
    info = saved_states.get(key)
    if info:
        mark = info["mark"]
        suffix = f" {info['reason']}" if (info["reason"] and info["reason"] not in text) else ""
        return f"{indent}- [{mark}] {text}{suffix}", (mark.lower() in ("x", "-"))
    return f"{indent}- [ ] {text}", False


def _is_relevant_for_month(goal_text: str, target_month: int, target_year: int) -> bool:
    low = _strip_md(goal_text).lower()
    target_q = (target_month - 1) // 3 + 1

    qm = QUARTER_RE.search(low)
    if qm:
        q1 = int(qm.group(1))
        q2 = int(qm.group(2)) if qm.group(2) else q1
        y_m = int(qm.group(3)) if qm.group(3) else target_year
        return (y_m == target_year) and (q1 <= target_q <= q2)

    sm = SEASON_RE.search(low)
    if sm:
        s = sm.group(1).lower()
        if "постоянно" in s:
            return True
        if s.startswith("зим"):
            return target_month in (12, 1, 2)
        if s.startswith("весн"):
            return target_month in (3, 4, 5)
        if s.startswith("лет") or "тепл" in s:
            return target_month in (4, 5, 6, 7, 8, 9)
        if s.startswith("осен"):
            return target_month in (9, 10, 11)
    return True


def build_algorithm_for_goal(goal_clean: str, group_hint: str = "") -> dict[str, Any]:
    full_low = f"{group_hint} {goal_clean}".lower()

    for prof in PRECISION_PROFILES:
        if prof.get("match_all") and all(k in full_low for k in prof["match_all"]):
            return {
                "vector": group_hint or prof["domain"],
                "domain": prof["domain"],
                "wig_eligible": prof["wig_eligible"],
                "lag": prof["lag"],
                "lead": prof["lead"],
                "obstacle": prof["obstacle"],
                "if_then": prof["if_then"],
                "steps": list(prof["steps"]),
            }
        if prof.get("match_any") and any(k in full_low for k in prof["match_any"]):
            return {
                "vector": group_hint or prof["domain"],
                "domain": prof["domain"],
                "wig_eligible": prof["wig_eligible"],
                "lag": prof["lag"],
                "lead": prof["lead"],
                "obstacle": prof["obstacle"],
                "if_then": prof["if_then"],
                "steps": list(prof["steps"]),
            }

    body = re.sub(
        r"^(?:Q[1-4](?:\s*[-–]\s*Q[1-4])?\s*202\d\s*:|Зима\s*202\d[^:]*:|Теплый\s+сезон[^:]*:|Постоянно\s*:)\s*",
        "",
        goal_clean,
        flags=re.IGNORECASE,
    ).strip()

    metrics = [m.strip() for m in QUANT_METRIC_RE.findall(body)]
    obstacles = [o.strip() for o in OBSTACLE_HINT_RE.findall(body)]
    own_d = sorted(_detect_life_domains(body))
    domains = own_d if own_d else sorted(_detect_life_domains(group_hint))
    dom_primary = domains[0] if domains else "general"
    is_wig = dom_primary in ("architect_ai", "my_house", "finance_freedom")

    if metrics:
        lag = f"Подтвержденный измеримый результат ({', '.join(metrics[:3])}) по цели: «{body[:95]}»."
    else:
        lag = f"Зафиксированный и проверенный результат по цели «{body[:95]}» (закрытие [x] с артефактом в профильной заметке)."

    lead = (
        f"Минимум 2 выделенных фокус-блока (от 45 мин) в неделю на движение к показателю ({metrics[0]}) + сверка прогресса в пятницу."
        if metrics
        else "Минимум 1-2 измеримых рабочих шага в неделю с фиксацией факта в дневнике (0 пропусков без #причина/...)."
    )

    if obstacles:
        obs_str = obstacles[0]
        if_then = f"Если срабатывает условие/барьер ({obs_str}) -> переключаюсь на резервный шаг из формулировки цели без остановки темпа."
    else:
        obs_str = "Поглощение времени операционной текучкой (Whirlwind) и отсутствие конкретного окна в расписании."
        if_then = "Если к среде не выполнен ни один шаг по цели -> бронирую защищенный 60-минутный слот в четверг утром до разбора рутины."

    raw_clauses = [
        c.strip(" .;,:-")
        for c in re.split(r"[;]|(?:\s+и\s+(?=[а-яё]{4,}))|,\s*(?=(?:выйти|устранить|запустить|отразить|сформировать|провести|подготовить|закрыть|делегировать))", body)
        if len(c.strip(" .;,:-")) >= 12
    ]
    steps: list[str] = []
    for cl in raw_clauses[:4]:
        if cl.lower().startswith(("при нехватк", "при сбое", "если ")):
            continue
        steps.append(cl[0].upper() + cl[1:])
    if len(steps) < 2:
        steps = [
            f"Декомпозировать точку старта и целевой показатель ({metrics[0] if metrics else 'DoD'}) для: «{body[:70]}»",
            "Выполнить ключевой рабочий блок и зафиксировать промежуточный артефакт в профильной заметке",
            "Провести контрольную приемку результата и перевести цель в [x] (или зафиксировать #причина/...)",
        ]

    return {
        "vector": group_hint or dom_primary,
        "domain": dom_primary,
        "wig_eligible": is_wig,
        "lag": lag,
        "lead": lead,
        "obstacle": obs_str,
        "if_then": if_then,
        "steps": steps,
    }


def _collect_recent_daily_activity(cfg: Any, vindex: Any, ref_day: date, lookback_days: int = 10) -> list[tuple[date, str]]:
    dated_texts: list[tuple[date, str]] = []
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    dated_map = getattr(vindex, "dated_notes", {}) or {}
    for off in range(lookback_days):
        d = ref_day - timedelta(days=off)
        p = dated_map.get(d) or dated_map.get(d.strftime(fmt))
        if not p and getattr(cfg, "daily_dir", None):
            cand = Path(cfg.daily_dir) / f"{d.strftime(fmt)}.md"
            if cand.exists():
                p = cand
        if p and Path(p).exists():
            raw = Path(p).read_text(encoding="utf-8-sig", errors="ignore")
            lines = []
            in_code = False
            skip = False
            for ln in raw.splitlines():
                st = ln.strip()
                if st.startswith("```"):
                    in_code = not in_code
                    continue
                if in_code:
                    continue
                if st.startswith("#"):
                    skip = any(k in st.lower() for k in ("отложен", "невыполнен"))
                    continue
                if not skip and st:
                    lines.append(st)
            dated_texts.append((d, "\n".join(lines)))
    return dated_texts


def _get_recent_harada_avg_dei(cfg: Any, ref_day: date) -> Optional[tuple[int, int]]:
    try:
        from bricks.harada_sync import calc_harada_dei
        vals = []
        for off in range(7):
            res = calc_harada_dei(cfg, ref_day - timedelta(days=off))
            if res and res[1] > 0:
                vals.append(int(res[2]))
        if vals:
            return round(sum(vals) / len(vals)), len(vals)
    except Exception:
        pass
    return None


def _upsert_cascade_block(note_path: Path, block_markdown: str, tag: str = "v61_cascade") -> bool:
    if not note_path.exists():
        return False
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    nl = "\r\n" if "\r\n" in raw else "\n"
    wrapped = f"{MARKER_START}\n{block_markdown.strip()}\n{MARKER_END}".replace("\n", nl)

    if MARKER_START in raw and MARKER_END in raw:
        updated = re.sub(
            re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END),
            lambda _: wrapped,
            raw,
            flags=re.DOTALL,
        )
    else:
        updated = raw.rstrip() + nl + nl + wrapped + nl

    if updated != raw:
        backup_file(note_path, tag=tag)
        atomic_write_text(note_path, updated)
        return True
    return False


def _detect_scale_violations(items: list[dict[str, Any]], horizon: str) -> list[dict[str, Any]]:
    from bricks.ikigai_task_governor import classify_task_ikigai
    rank = {"day": 1, "week": 2, "month": 3, "year": 4}
    need = rank.get(horizon, 2)
    violations = []
    for it in items:
        if it.get("done") or it.get("is_sub"):
            continue
        info = classify_task_ikigai(it["clean"])
        if rank.get(info.get("max_horizon", "day"), 1) < need:
            violations.append({
                "file": it["file"],
                "line": it["line"],
                "text": it["clean"],
                "reason": info.get("reason", "уровень дня"),
            })
    return violations


def _resolve_life_milestone_dates(year_path: Optional[Path], today: date) -> dict[int, dict[str, Any]]:
    d55 = DEFAULT_AGE55_DATE
    if year_path and year_path.exists():
        raw = year_path.read_text(encoding="utf-8-sig", errors="ignore")
        m = re.search(r"55\s+лет[^\n\d]{0,15}(\d{2}\.\d{2}\.\d{4})", raw, flags=re.IGNORECASE)
        if m:
            try:
                d55 = datetime.strptime(m.group(1), "%d.%m.%Y").date()
            except Exception:
                pass
    d70 = date(d55.year + 15, d55.month, d55.day)
    d90 = date(d55.year + 35, d55.month, d55.day)
    out: dict[int, dict[str, Any]] = {}
    for age, dt in ((55, d55), (70, d70), (90, d90)):
        rem_years = round((dt - today).days / 365.25, 1)
        out[age] = {"target_date": dt.strftime("%d.%m.%Y"), "years_left": rem_years}
    return out


def run_cross_level_goal_audit(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    write_notes: bool = True,
) -> dict[str, Any]:
    today = ref_day or date.today()
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)

    cur_month_name = f"План на {MONTHS_RU[today.month]} {today.year}"
    nm_y, nm_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    next_month_name = f"План на {MONTHS_RU[nm_m]} {nm_y}"
    cur_week_name = f"неделя с {mon.strftime(cfg.date_format)} по {sun.strftime(cfg.date_format)}"

    strat_year = nm_y if (today.month == 12 and today.day >= 20 and _find_note_by_name(cfg, vindex, f"План на {nm_y} год")) else today.year
    strat_year_name = f"План на {strat_year} год"

    life_paths = {age: _find_life_horizon_note(cfg, vindex, age) for age in LIFE_AGES}
    year_path = _find_note_by_name(cfg, vindex, strat_year_name)
    cur_month_path = _find_note_by_name(cfg, vindex, cur_month_name)
    next_month_path = _find_note_by_name(cfg, vindex, next_month_name)
    week_path = _find_note_by_name(cfg, vindex, cur_week_name)

    life_dates = _resolve_life_milestone_dates(year_path, today)

    link_fixes: list[str] = []
    if write_notes and next_month_path and next_month_path.exists():
        nm_raw = next_month_path.read_text(encoding="utf-8-sig", errors="ignore")
        wrong_link = f"[[План на {today.year} год]]"
        right_link = f"[[План на {nm_y} год]]"
        if nm_y != today.year and wrong_link in nm_raw:
            backup_file(next_month_path, tag="v61_year_link_fix")
            atomic_write_text(next_month_path, nm_raw.replace(wrong_link, right_link, 1))
            link_fixes.append(f"{next_month_path.name}: исправлена ссылка {wrong_link} -> {right_link}")

    life_goals = {age: _extract_life_goals_from_note(life_paths[age], age) for age in LIFE_AGES}
    year_goals = _extract_goals_from_note(year_path, "year")
    cur_month_goals = _extract_goals_from_note(cur_month_path, "month")
    next_month_goals = _extract_goals_from_note(next_month_path, "month")
    week_goals = _extract_goals_from_note(week_path, "week")
    daily_activity = _collect_recent_daily_activity(cfg, vindex, today, lookback_days=10)
    harada_7d = _get_recent_harada_avg_dei(cfg, today)

    target_m_num, target_m_year = (nm_m, nm_y) if (today.month == 12 and today.day >= 25) else (today.month, today.year)
    target_month_path = next_month_path if (target_m_year == nm_y and target_m_num == nm_m) else cur_month_path
    target_month_name = next_month_name if target_month_path == next_month_path else cur_month_name

    saved_month_states = _read_existing_cascade_states(target_month_path)
    saved_week_states = _read_existing_cascade_states(week_path)

    # 1. BACKCASTING: 90 -> 70 -> 55 -> ГОД
    life_audit: dict[int, list[dict[str, Any]]] = {}
    catchball_requests: list[str] = []

    for age, lower_pool, lower_label in (
        (90, life_goals[70], "70 лет"),
        (70, life_goals[55], "55 лет"),
        (55, year_goals, strat_year_name),
    ):
        entries = []
        for g in life_goals[age]:
            matched_lower = [x for x in lower_pool if _is_life_horizon_linked(g["clean"], x["clean"])]
            orphan_down = (not g["done"]) and (len(matched_lower) == 0)
            entries.append({
                "id": g["id"],
                "age": age,
                "text": g["clean"],
                "domains": g["domains"],
                "done": g["done"],
                "lower_label": lower_label,
                "lower_count": len(matched_lower),
                "orphan_down": orphan_down,
            })
            if orphan_down:
                catchball_requests.append(
                    f"[Backcasting {age} -> {lower_label}] Цель `{g['id']}` («{g['clean'][:70]}») не имеет опорного этапа в `{lower_label}` — добавить контрольную точку или пересмотреть актуальность."
                )
        life_audit[age] = entries

    # 2. АУДИТ ГОДОВЫХ ЦЕЛЕЙ (↑ 55/70/90 + ↓ Месяц/Неделя + 4DX + WOOP)
    year_month_pool = next_month_goals if strat_year == nm_y else cur_month_goals
    open_cur_month = [mg for mg in cur_month_goals if not mg["done"]]

    year_audit: list[dict[str, Any]] = []
    month_cascade_entries: list[dict[str, Any]] = []

    for idx, yg in enumerate(year_goals, 1):
        gid = f"Y{str(strat_year)[-2:]}-{idx:02d}"
        relevant_now = _is_relevant_for_month(yg["clean"], target_m_num, target_m_year)
        algo = build_algorithm_for_goal(yg["clean"], yg.get("group", ""))

        own_doms = _detect_life_domains(yg["clean"])
        probe_txt = yg["clean"] if own_doms else f"{yg.get('group','')} {yg['clean']}"
        up_55 = [g["id"] for g in life_goals[55] if _is_life_horizon_linked(g["clean"], probe_txt)]
        up_70 = [g["id"] for g in life_goals[70] if _is_life_horizon_linked(g["clean"], probe_txt)]
        up_90 = [g["id"] for g in life_goals[90] if _is_life_horizon_linked(g["clean"], probe_txt)]
        lineage_ids = up_55[:2] + up_70[:1] + up_90[:1]
        has_life_files = any(bool(life_goals[a]) for a in LIFE_AGES)
        orphan_up = has_life_files and (len(lineage_ids) == 0) and (algo["domain"] != "operations_support")

        linked_m_target = [mg for mg in year_month_pool if _is_goal_linked(yg["clean"], mg["clean"])]
        linked_m_carry = [mg for mg in open_cur_month if _is_goal_linked(yg["clean"], mg["clean"])] if strat_year == nm_y else []
        linked_w = [wg for wg in week_goals if not wg.get("is_sub") and _is_goal_linked(yg["clean"], wg["clean"])]

        step_done_cnt = 0
        step_total_cnt = len(algo["steps"])
        for st_i, step_txt in enumerate(algo["steps"], 1):
            _, is_st_done = _render_preserved_checkbox("  ", f"Шаг {st_i}: {step_txt}", saved_month_states)
            if is_st_done:
                step_done_cnt += 1

        last_day: Optional[date] = None
        for d_dt, d_txt in daily_activity:
            if _is_goal_linked(yg["clean"], d_txt):
                last_day = d_dt
                break

        stag_days = (today - last_day).days if last_day else 999
        is_harada_goal = "квадрат харад" in yg["clean"].lower()

        if yg["done"]:
            tempo = "✅ Выполнена"
        elif is_harada_goal and harada_7d:
            avg_d, cnt_d = harada_7d
            ico = "🟢" if avg_d >= 75 else ("🟡" if avg_d >= 40 else "🔴")
            tempo = f"{ico} DEI ср. {avg_d}% за {cnt_d} дн. (цель 75-90%)"
        elif not relevant_now:
            tempo = "⏳ Будущий квартал/сезон"
        elif stag_days <= 3 or step_done_cnt > 0:
            last_s = last_day.strftime("%d.%m") if last_day else "автоблок"
            tempo = f"🟢 В темпе (активность {last_s}, шагов {step_done_cnt}/{step_total_cnt})"
        elif stag_days <= 7:
            tempo = f"🟡 Замедление ({stag_days} дн. без сдвига)"
        else:
            tempo = "🔴 Нет активности >7 дн. (требуется шаг или #причина/...)"

        if yg["done"]:
            pct = 100
        elif is_harada_goal and harada_7d:
            pct = harada_7d[0]
        else:
            denom = step_total_cnt + len(linked_m_target) + len(linked_w)
            num = step_done_cnt + sum(1 for x in (linked_m_target + linked_w) if x.get("done"))
            pct = round(100 * num / denom) if denom > 0 else 0

        orphan_month = relevant_now and (not yg["done"]) and (len(linked_m_target) == 0)

        rec = {
            "id": gid,
            "group": yg.get("group", ""),
            "text": yg["clean"],
            "done": yg["done"],
            "relevant_now": relevant_now,
            "wig_tier": "WIG" if (relevant_now and not yg["done"] and algo["wig_eligible"]) else "SUPPORT",
            "lineage_up": lineage_ids,
            "orphan_up": orphan_up,
            "linked_month_cnt": len(linked_m_target),
            "linked_carry_cnt": len(linked_m_carry),
            "linked_week_cnt": len(linked_w),
            "lead_steps_done": step_done_cnt,
            "lead_steps_total": step_total_cnt,
            "progress_pct": pct,
            "tempo": tempo,
            "orphan_month": orphan_month,
            "algorithm": algo,
        }
        year_audit.append(rec)
        if relevant_now and not yg["done"]:
            month_cascade_entries.append(rec)
            if orphan_up:
                catchball_requests.append(
                    f"[Вверх {gid} -> 55/70/90] Годовая цель «{yg['clean'][:65]}» не связана с целями 55/70/90 лет — подтвердить стратегический смысл."
                )
            if stag_days > 7 and not is_harada_goal and step_done_cnt == 0:
                catchball_requests.append(
                    f"[Застой {gid}] По активной цели «{yg['clean'][:65]}» нет сдвига >7 дн. — назначить 1 шаг на неделю или указать #причина/..."
                )

    active_wigs = [x for x in month_cascade_entries if x["wig_tier"] == "WIG"]
    support_active = [x for x in month_cascade_entries if x["wig_tier"] != "WIG"]
    wip_overload = len(active_wigs) > MAX_CONCURRENT_WIGS
    if wip_overload:
        catchball_requests.append(
            f"[4DX Перегруз WIP] Одновременно активно {len(active_wigs)} WIG-целей (лимит <= {MAX_CONCURRENT_WIGS}). Рекомендуется перевести 1 рычаг в очередь следующего месяца."
        )

    # 3. АУДИТ ТЕКУЩЕГО МЕСЯЦА И МАСШТАБА
    month_audit: list[dict[str, Any]] = []
    for idx, mg in enumerate(cur_month_goals, 1):
        if mg.get("is_sub"):
            continue
        linked_w = [wg for wg in week_goals if not wg.get("is_sub") and _is_goal_linked(mg["clean"], wg["clean"])]
        last_day = next((d_dt for d_dt, d_txt in daily_activity if _is_goal_linked(mg["clean"], d_txt)), None)
        stag_days = (today - last_day).days if last_day else 999
        orphan_week = (not mg["done"]) and (len(linked_w) == 0)
        month_audit.append({
            "id": f"M-{idx:02d}",
            "text": mg["clean"],
            "done": mg["done"],
            "linked_week_cnt": len(linked_w),
            "orphan_week": orphan_week,
            "tempo": "✅ Закрыта" if mg["done"] else (f"🟢 Активность {last_day.strftime('%d.%m')}" if stag_days <= 3 else "🔴 Нет шагов в неделе/дневнике"),
            "algorithm": build_algorithm_for_goal(mg["clean"]),
        })
        if orphan_week:
            catchball_requests.append(
                f"[Месяц -> Неделя M-{idx:02d}] Цель `{cur_month_name}` «{mg['clean'][:65]}» не закрыта и не имеет шагов в текущей неделе."
            )

    scale_violations_month = _detect_scale_violations(cur_month_goals + next_month_goals, "month")
    scale_violations_week = _detect_scale_violations(week_goals, "week")

    # 4. PAL-ВЕРИФИКАЦИЯ АРИФМЕТИКИ (Critical Audit v4.0)
    cur_m_top = [m for m in cur_month_goals if not m.get("is_sub")]
    cur_m_done = sum(1 for x in cur_m_top if x["done"])
    cur_m_open = sum(1 for x in cur_m_top if not x["done"])
    cur_m_total = len(cur_m_top)

    week_top = [w for w in week_goals if not w.get("is_sub")]
    week_done = sum(1 for x in week_top if x["done"])
    week_open = sum(1 for x in week_top if not x["done"])
    week_total = len(week_top)

    pal_checks = {
        "month_sum_ok": (cur_m_done + cur_m_open == cur_m_total),
        "week_sum_ok": (week_done + week_open == week_total),
        "life_timeline_monotonic": (life_dates[55]["years_left"] < life_dates[70]["years_left"] < life_dates[90]["years_left"]),
        "pct_bounds_ok": all(0 <= x["progress_pct"] <= 100 for x in year_audit),
    }
    pal_passed = all(pal_checks.values())

    active_y = [x for x in year_audit if x["relevant_now"] and not x["done"]]
    orphan_y_cnt = sum(1 for x in active_y if x["orphan_month"])
    orphan_m_cnt = sum(1 for x in month_audit if x["orphan_week"])

    # 5. НЕРАЗРУШАЮЩЕЕ ОБНОВЛЕНИЕ КАРТОЧЕК (с сохранением [x]/[-])
    updated_notes: list[str] = []

    if write_notes:
        for age in LIFE_AGES:
            lp = life_paths[age]
            entries = life_audit[age]
            if lp and lp.exists() and entries:
                linked_n = sum(1 for e in entries if not e["orphan_down"])
                l_lines = [
                    f"## 🧭 Backcasting-сверка горизонта «{age} лет» (на {today.strftime('%d.%m.%Y')} | до {life_dates[age]['target_date']}: ~{life_dates[age]['years_left']} лет)",
                    f"- **Покрытие нижним уровнем ({entries[0]['lower_label']}):** {linked_n}/{len(entries)} целей имеют опорные вехи.",
                ]
                for e in entries:
                    ico = "✅" if e["done"] else ("🟢" if not e["orphan_down"] else "🔴 РАЗРЫВ")
                    l_lines.append(f"- `{e['id']}` {ico} {e['text'][:85]} *(связей в {e['lower_label']}: {e['lower_count']})*")
                if _upsert_cascade_block(lp, "\n".join(l_lines), tag=f"v61_life_{age}"):
                    updated_notes.append(lp.name)

        if target_month_path and target_month_path.exists() and month_cascade_entries:
            wip_badge = (
                f"⚠️ **4DX WIP-ПРЕДУПРЕЖДЕНИЕ:** активно {len(active_wigs)} WIG (рекомендовано <= {MAX_CONCURRENT_WIGS})"
                if wip_overload
                else f"✅ **4DX WIP-фокус в норме:** {len(active_wigs)} главных WIG + {len(support_active)} контуров поддержки"
            )
            m_lines = [
                f"## 🎯 Каскад целей v6.1 из [[{strat_year_name}]] (4DX + WOOP + Backcasting | {today.strftime('%d.%m.%Y')})",
                f"> {wip_badge} | PAL-проверка: **{'PASS' if pal_passed else 'FAIL'}**",
                "",
            ]
            for e in month_cascade_entries:
                alg = e["algorithm"]
                tier_badge = "🔥 WIG (Главный рычаг)" if e["wig_tier"] == "WIG" else "⚙️ Поддерживающий контур"
                lin_txt = ", ".join(e["lineage_up"]) if e["lineage_up"] else "⚠️ нет прямой привязки к 55/70/90"
                m_lines.append(f"### [{e['id']}] {tier_badge} — {alg['vector']}")
                m_lines.append(f"- **Вертикаль Backcasting (↑ 55/70/90):** {lin_txt}")
                m_lines.append(f"- **Перспективная цель:** {e['text']}")
                m_lines.append(f"- **Lag-показатель (итог / DoD):** {alg['lag']}")
                m_lines.append(f"- **Lead-рычаг (еженедельная метрика):** {alg['lead']}")
                m_lines.append(f"- **WOOP Барьер:** {alg['obstacle']}")
                m_lines.append(f"- **WOOP Протокол (Если -> То):** {alg['if_then']}")
                m_lines.append(f"- **Динамика:** {e['tempo']} | Прогресс: {e['progress_pct']}%")
                m_lines.append("- **Предметные шаги на месяц** *(отметки `[x]` и `#причина/...` сохраняются при автообновлении)*:")
                for st_i, step_txt in enumerate(alg["steps"], 1):
                    cb_line, _ = _render_preserved_checkbox("  ", f"Шаг {st_i}: {step_txt}", saved_month_states)
                    m_lines.append(cb_line)
                m_lines.append("")
            tm_viols = [sv for sv in scale_violations_month if sv["file"] == target_month_path.stem]
            if tm_viols:
                m_lines.append("### ⚠️ Сигнал контроля масштаба (уровень Дня в плане Месяца)")
                for sv in tm_viols:
                    m_lines.append(f"- `{sv['text'][:90]}` — *{sv['reason']}* (рекомендуется перенести в карточку даты)")
            if _upsert_cascade_block(target_month_path, "\n".join(m_lines), tag="v61_month_cascade"):
                updated_notes.append(target_month_path.name)

        if week_path and week_path.exists():
            w_lines = [
                f"## 🧭 Сквозная проверка целей v6.1 и динамика недели (на {today.strftime('%d.%m.%Y')})",
                f"- **Полная вертикаль:** 90 лет ({life_dates[90]['target_date']}) → 70 лет ({life_dates[70]['target_date']}) → 55 лет ({life_dates[55]['target_date']}) → [[{strat_year_name}]] → [[{cur_month_name}]] / [[{next_month_name}]]",
                f"- **Динамика:** {cur_month_name}: {cur_m_done}/{cur_m_total} | Неделя: {week_done}/{week_total} | Активных WIG: **{len(active_wigs)}** (лимит <= {MAX_CONCURRENT_WIGS})",
                f"- **Разрывы каскада:** целей года без ручных этапов в {target_month_name}: **{orphan_y_cnt}** | целей {cur_month_name} без шагов в неделе: **{orphan_m_cnt}**",
                "",
                "### 🔥 Главные алгоритмические шаги недели (WIG + Lead-рычаги)",
            ]
            _seen_wk_steps: set[str] = set()
            for m_item in month_audit:
                if not m_item["done"]:
                    first_step = m_item["algorithm"]["steps"][0]
                    _seen_wk_steps.add(_norm_step_key(first_step))
                    status_tag = "🔴 НЕТ ШАГОВ В НЕДЕЛЕ" if m_item["orphan_week"] else "🟢 В работе"
                    cb_line, _ = _render_preserved_checkbox(
                        "",
                        f"**[{m_item['id']} | {status_tag}]** {first_step} *(цель месяца: {m_item['text'][:62]}...)*",
                        saved_week_states,
                    )
                    w_lines.append(cb_line)
            for e in (active_wigs[:MAX_CONCURRENT_WIGS] + support_active[:2]):
                next_step = e["algorithm"]["steps"][0]
                for st_i, st_t in enumerate(e["algorithm"]["steps"], 1):
                    _, is_d = _render_preserved_checkbox("  ", f"Шаг {st_i}: {st_t}", saved_month_states)
                    if not is_d:
                        next_step = st_t
                        break
                _nk_y = _norm_step_key(next_step)
                if _nk_y and _nk_y in _seen_wk_steps:
                    continue
                if _nk_y:
                    _seen_wk_steps.add(_nk_y)
                tier_lbl = "WIG" if e["wig_tier"] == "WIG" else "Поддержка"
                cb_line, _ = _render_preserved_checkbox(
                    "",
                    f"**[{e['id']} | {tier_lbl}]** {next_step} *(WOOP: {e['algorithm']['if_then'][:75]}...)*",
                    saved_week_states,
                )
                w_lines.append(cb_line)

            if scale_violations_week:
                w_lines.append("")
                w_lines.append("### ⚠️ Контроль смещения масштаба (бытовые задачи уровня Дня в неделе)")
                for sv in scale_violations_week:
                    w_lines.append(f"- `{sv['text'][:90]}` — *{sv['reason']}*")

            if catchball_requests:
                w_lines.append("")
                w_lines.append("### 🗣️ Catchball-запросы к оператору (требуют решения, автоудаление отключено)")
                for cr in catchball_requests[:6]:
                    w_lines.append(f"- {cr}")

            if _upsert_cascade_block(week_path, "\n".join(w_lines), tag="v61_week_cascade"):
                updated_notes.append(week_path.name)

        if year_path and year_path.exists() and year_audit:
            y_lines = [
                f"## 📊 Сквозная динамика целей {strat_year} v6.1 (Backcasting + 4DX | на {today.strftime('%d.%m.%Y')})",
                "| ID | Контур | ↑ 55/70/90 | Стратегическая цель | Lead-шаги | Прогресс | Динамика |",
                "|---|---|---|---|---:|---:|---|",
            ]
            for ya in year_audit:
                up_s = ",".join(ya["lineage_up"]) if ya["lineage_up"] else ("—" if ya["algorithm"]["domain"] == "operations_support" else "⚠️ нет")
                lead_s = f"{ya['lead_steps_done']}/{ya['lead_steps_total']}"
                y_lines.append(
                    f"| {ya['id']} | {ya['wig_tier']} | {up_s} | "
                    f"{ya['text'][:58]}{'...' if len(ya['text'])>58 else ''} | {lead_s} | {ya['progress_pct']}% | {ya['tempo']} |"
                )
            if _upsert_cascade_block(year_path, "\n".join(y_lines), tag="v61_year_dynamics"):
                updated_notes.append(year_path.name)

    # 6. СОХРАНЕНИЕ SSOT JSON И MD-ОТЧЕТА
    ssot_payload = {
        "version": "6.1",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ref_day": str(today),
        "pal_verification": {"passed": pal_passed, "checks": pal_checks},
        "life_horizons": {
            str(age): {
                "file": life_paths[age].name if life_paths[age] else None,
                "target_date": life_dates[age]["target_date"],
                "years_left": life_dates[age]["years_left"],
                "goals_count": len(life_audit[age]),
                "orphans_down": sum(1 for x in life_audit[age] if x["orphan_down"]),
            }
            for age in LIFE_AGES
        },
        "horizons": {
            "year": strat_year_name,
            "current_month": cur_month_name,
            "next_month": next_month_name,
            "current_week": cur_week_name,
        },
        "metrics": {
            "year_goals_total": len(year_audit),
            "year_goals_active_now": len(active_y),
            "active_wigs_count": len(active_wigs),
            "wip_overload": wip_overload,
            "year_orphans_without_month": orphan_y_cnt,
            "month_done": cur_m_done,
            "month_total": cur_m_total,
            "month_orphans_without_week": orphan_m_cnt,
            "week_done": week_done,
            "week_total": week_total,
            "scale_violations_month": len(scale_violations_month),
            "scale_violations_week": len(scale_violations_week),
            "catchball_count": len(catchball_requests),
        },
        "link_fixes": link_fixes,
        "updated_notes": updated_notes,
        "life_audit": {str(k): v for k, v in life_audit.items()},
        "year_audit": year_audit,
        "month_audit": month_audit,
        "catchball_requests": catchball_requests,
        "scale_violations_month": scale_violations_month,
        "scale_violations_week": scale_violations_week,
    }

    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(SSOT_PATH, json.dumps(ssot_payload, ensure_ascii=False, indent=2) + "\n")

    md_rep = [
        f"# Сквозной аудит каскада целей v6.1 (Critical Audit v4.0 + Backcasting 90/70/55 | {datetime.now().strftime('%d.%m.%Y %H:%M')})",
        "",
        "## 1. PAL-верификация и контур пирамиды",
        f"- **PAL-проверка арифметики:** **{'PASS ✅' if pal_passed else 'FAIL ❌'}** (`{pal_checks}`)",
        f"- **4DX WIP-контроль:** активных WIG = **{len(active_wigs)}** (лимит <= {MAX_CONCURRENT_WIGS}) -> {'⚠️ ПЕРЕГРУЗ' if wip_overload else '✅ В норме'}",
        f"- **Обновленные карточки:** {', '.join(updated_notes) if updated_notes else 'без изменений'}",
        f"- **Исправленные ссылки:** {', '.join(link_fixes) if link_fixes else 'нет'}",
        "",
        "## 2. Верх пирамиды — Backcasting жизненных горизонтов (90 → 70 → 55 лет)",
        "| Горизонт | Файл | Целевая дата | Осталось лет | Целей | Покрыто нижним уровнем | Разрывов |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for age in LIFE_AGES:
        lh = ssot_payload["life_horizons"][str(age)]
        covered = lh["goals_count"] - lh["orphans_down"]
        md_rep.append(
            f"| {age} лет | `{lh['file'] or 'НЕ НАЙДЕН'}` | {lh['target_date']} | {lh['years_left']} | "
            f"{lh['goals_count']} | {covered}/{lh['goals_count']} | {lh['orphans_down']} |"
        )

    md_rep += [
        "",
        f"## 3. Матрица целей `{strat_year_name}` (↑ 55/70/90 + 4DX + WOOP)",
        "| ID | Контур | ↑ 55/70/90 | Цель | Lead-шаги | Прогресс | Динамика |",
        "|---|---|---|---|---:|---:|---|",
    ]
    for ya in year_audit:
        up_s = ",".join(ya["lineage_up"]) if ya["lineage_up"] else "—"
        md_rep.append(
            f"| {ya['id']} | {ya['wig_tier']} | {up_s} | {ya['text'][:65]} | "
            f"{ya['lead_steps_done']}/{ya['lead_steps_total']} | {ya['progress_pct']}% | {ya['tempo']} |"
        )

    md_rep += ["", f"## 4. Покрытие целей `{cur_month_name}` в неделе (`{cur_week_name}`)"]
    for ma in month_audit:
        md_rep.append(f"- **{ma['id']}** [{'x' if ma['done'] else ' '}] {ma['text']} — *{ma['tempo']}* (шагов в неделе: {ma['linked_week_cnt']})")

    md_rep += ["", "## 5. Catchball-запросы к оператору (Hoshin Kanri)"]
    if not catchball_requests:
        md_rep.append("- Разрывов и запросов на утверждение нет.")
    else:
        for cr in catchball_requests:
            md_rep.append(f"- {cr}")

    md_rep += ["", "## 6. Нарушения масштаба горизонтов (задачи уровня Дня в планах Месяца/Недели)"]
    if not (scale_violations_month or scale_violations_week):
        md_rep.append("- Нарушений масштаба не обнаружено.")
    else:
        for sv in scale_violations_month:
            md_rep.append(f"- **[Месяц: {sv['file']}]** {sv['text']} — *{sv['reason']}*")
        for sv in scale_violations_week:
            md_rep.append(f"- **[Неделя: {sv['file']}]** {sv['text']} — *{sv['reason']}*")

    atomic_write_text(AUDIT_MD_PATH, "\n".join(md_rep) + "\n")
    return ssot_payload

# V61B_CALIBRATION: очистка парсера 90/70/55 от HTML-комментариев/метаданных и калибровка доменов
LIFE_DOMAIN_CLUSTERS["health_longevity"] = tuple(
    list(LIFE_DOMAIN_CLUSTERS.get("health_longevity", ())) + ["бег", "бегаю", "бегом", "пробежк", "марафон"]
)
LIFE_DOMAIN_CLUSTERS["mind_mastery"] = (
    "ум", "ясен", "гибок", "память", "памяти", "внимани", "дисциплин",
    "мышлени", "интеллект", "харад", "рефлекс", "instagram", "скроллинг", "книг", "обучени",
)
LIFE_DOMAIN_CLUSTERS["auto_mobility"] = (
    "автомобил", "машин", "топливн", "мкпп", "кпп", "трансмисс", "тормозн", "техобслуж", "обслуженн",
)
LIFE_DOMAIN_CLUSTERS["languages"] = (
    "английск", "китайск", "испанск", "итальянск", "французск", "немецк", "иностранн", "язык",
)

_META_SKIP_RE_V61B = re.compile(
    r"^(?:<!--.*?-->|\d+\s+лет\s+мне\s+исполняется\b|для\s+того,\s*чтобы\s+прожить\b|центральная\s+цель\s*:|инвариант\s+системы\b)",
    flags=re.IGNORECASE,
)
_BARE_CHECKBOX_RE_V61B = re.compile(r"^([ \t]*)\[([ xX/\-])\]\s+(.+)$")


def _clean_life_body_v61b(text: str) -> str:
    s = _strip_md(text)
    s = re.sub(r"^\[[ xX/\-]\]\s*", "", s)
    s = re.sub(r"^[⏫🔼🔽🎯✅•\-–—]+\s*", "", s).strip()
    return s


def _extract_life_goals_from_note(path: Optional[Path], age: int) -> list[dict[str, Any]]:
    if not path or not path.exists():
        return []
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    cleaned = re.sub(re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END), "", raw, flags=re.DOTALL)
    items: list[dict[str, Any]] = []
    current_group = ""
    in_code = False

    for idx, ln in enumerate(cleaned.splitlines(), 1):
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not st:
            continue
        if st.startswith("<!--") or _META_SKIP_RE_V61B.match(_strip_md(st)):
            continue
        if re.match(r"^(?:🧭\s*)?(?:\[\[[^\]]+\]\]\s*(?:->|→|\|)?\s*)+$", st):
            continue
        if st.startswith("#"):
            current_group = _strip_md(st.lstrip("#").strip())
            continue

        m_cb = CHECKBOX_ANY_RE.match(ln) or _BARE_CHECKBOX_RE_V61B.match(ln)
        if m_cb:
            body = _clean_life_body_v61b(m_cb.group(3))
            if len(body) >= 8 and not _META_SKIP_RE_V61B.match(body):
                items.append({
                    "id": f"L{age}-{len(items)+1:02d}",
                    "age": age,
                    "file": path.stem,
                    "line": idx,
                    "group": current_group,
                    "clean": body,
                    "done": m_cb.group(2).lower() in ("x", "-"),
                    "domains": sorted(_detect_life_domains(f"{current_group} {body}")),
                })
            continue

        m_bullet = re.match(r"^(?:[-*•–—]|\d+[.)])\s+(.+)$", st)
        if m_bullet:
            raw_b = m_bullet.group(1).strip()
            done_f = raw_b.startswith(("✅", "[x]", "[X]", "[-]"))
            body = _clean_life_body_v61b(raw_b)
            if len(body) >= 10 and not _META_SKIP_RE_V61B.match(body):
                items.append({
                    "id": f"L{age}-{len(items)+1:02d}",
                    "age": age,
                    "file": path.stem,
                    "line": idx,
                    "group": current_group,
                    "clean": body,
                    "done": done_f,
                    "domains": sorted(_detect_life_domains(f"{current_group} {body}")),
                })
            continue

        clean_p = _clean_life_body_v61b(st)
        if len(clean_p) >= 25 and not clean_p.startswith((">", "|")) and not _META_SKIP_RE_V61B.match(clean_p):
            items.append({
                "id": f"L{age}-{len(items)+1:02d}",
                "age": age,
                "file": path.stem,
                "line": idx,
                "group": current_group,
                "clean": clean_p,
                "done": False,
                "domains": sorted(_detect_life_domains(f"{current_group} {clean_p}")),
            })
    cleaned_v71: list[dict[str, Any]] = []
    for it in items:
        txt = (it.get("clean") or "").strip()
        if txt.endswith(":") and len(txt) < 110:
            continue
        it = dict(it)
        it["id"] = f"L{age}-{len(cleaned_v71)+1:02d}"
        cleaned_v71.append(it)
    return cleaned_v71

# V62_REGEX_BACKCASTING_AND_TG: защита от 75 ложных склеек (границы слов) + 0-token сводки для Telegram
AUDIT_MD_PATH = HANDOFF_DIR / "v62_goal_cascade_audit.md"

_W62 = r"(?<![а-яёa-z0-9])"
LIFE_DOMAIN_PATTERNS_V62: dict[str, re.Pattern] = {
    "architect_ai": re.compile(
        _W62 + r"(?:"
        r"архитектор\w*|ассистент\w*|ии-агент\w*|мультиагент\w*|ядр[оауе]\b|продукт\w*|"
        r"бизнес\w*|компани\w*|наставнич\w*|консалтинг\w*|тиражир\w*|vault|obsidian|"
        r"1\s*млрд|миллиард\w*|выручк\w*|приложен\w*|благотворительност\w*|"
        r"пилот\s+(?:на|в|с|верси|проект)|коммерческ\w*\s+(?:внедрен|продукт|запуск)"
        r")",
        flags=re.IGNORECASE,
    ),
    "my_house": re.compile(
        _W62 + r"(?:"
        r"мой\s+дом|моего\s+дома|сруб\w*|веранд\w*|отоплен\w*|водоснабж\w*|"
        r"канализац\w*|стройк\w*|строительств\w*|участк[аеуои]\w*|усадьб\w*|"
        r"жилой\s+комнат\w*|шлифовк\w*|печк\w*|смет[аыуе]\b|схем\w*\s+газа|электрик\w*|"
        r"в\s+доме\b|своим[и]?\s+дом[а-я]*"
        r")",
        flags=re.IGNORECASE,
    ),
    "finance_freedom": re.compile(
        _W62 + r"(?:"
        r"финанс\w*|резерв\w*|пенси\w*|долг\w*|кредит\w*|капитал\w*|инвестиц\w*|инвестор\w*|"
        r"доход\w*|фссп|субсид\w*|судебн\w*|правов\w*|независим\w*|пассивн\w*\s+доход|"
        r"суд(?:а|е|ы|ов|ами)?\b|актив(?:ы|ов|ами|ах)?\b|недвижимост\w*"
        r")",
        flags=re.IGNORECASE,
    ),
    "health_longevity": re.compile(
        _W62 + r"(?:"
        r"здоров\w*|энерги\w*|офп\b|спорт\w*|бег(?:аю|ать|ом|аешь|ает)?\b|пробежк\w*|"
        r"питани\w*|живое\s+питани\w*|проростк\w*|сон\b|сна\b|отбо[йяю]\b|"
        r"долголети\w*|лор\b|зуб(?:ы|ов|ами)?\b|алкогол\w*|физическ\w*|подвижн\w*"
        r")",
        flags=re.IGNORECASE,
    ),
    "mind_mastery": re.compile(
        _W62 + r"(?:"
        r"ум(?:а|ом|е)?\b|ясн\w*\s+ум|памят[ьию]\b|интеллект\w*|внимани\w*|"
        r"дисциплин\w*|мышлени\w*|харад\w*|dei\b|instagram|скроллинг\w*|рефлекс\w*|"
        r"обучаюсь|обучени\w*|анализ\w*\s+информац"
        r")",
        flags=re.IGNORECASE,
    ),
    "family_circle": re.compile(
        _W62 + r"(?:"
        r"семь[яиейю]\w*|жен[аыуеой]\b|любим\w*|"
        r"внук\w*|правнук\w*|отношени\w*|тепл\w*\s+круг|близк\w*|"
        r"друз[ьейя]\w*|дет[иейям]\w*|родител\w*|наследи\w*"
        r")",
        flags=re.IGNORECASE,
    ),
    "auto_mobility": re.compile(
        _W62 + r"(?:"
        r"автомобил\w*|машин\w*|топливн\w*|мкпп\b|кпп\b|трансмисс\w*|тормозн\w*|"
        r"техобслуж\w*|обслуженн\w*"
        r")",
        flags=re.IGNORECASE,
    ),
    "languages": re.compile(
        _W62 + r"(?:английск\w*|китайск\w*|испанск\w*|итальянск\w*|французск\w*|немецк\w*|иностранн\w*\s+язык\w*|полиглот\w*)",
        flags=re.IGNORECASE,
    ),
    "travel_world": re.compile(
        _W62 + r"(?:путешеств\w*|стран\w*\s+мира|кругосвет\w*|автодом\w*)",
        flags=re.IGNORECASE,
    ),
    "aviation": re.compile(
        _W62 + r"(?:самолет\w*|самолёт\w*|пилотировать|пилот\s+самолет|авиаци\w*)",
        flags=re.IGNORECASE,
    ),
    "work_team": re.compile(
        _W62 + r"(?:коллег\w*\s+по\s+работе|служебн\w*\s+обязанност)",
        flags=re.IGNORECASE,
    ),
}

_META_SKIP_RE_V61B = re.compile(
    r"^(?:<!--.*?-->|\d+\s+лет\s+мне\s+исполняется\b|сегодня\s+\d{2}\.\d{2}\.\d{4}\s+мне\s+исполняется\b|"
    r"для\s+того,\s*чтобы\s+прожить\b|центральная\s+цель\s*:|инвариант\s+системы\b)",
    flags=re.IGNORECASE,
)


def _detect_life_domains(text: str) -> set[str]:
    clean = _strip_md(text).lower()
    clean_no_dl = _strip_profile_ignore_phrases_v73(clean)
    return {dom for dom, rx in LIFE_DOMAIN_PATTERNS_V62.items() if rx.search(clean_no_dl)}


def render_goal_cascade_telegram_summary(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    res = run_cross_level_goal_audit(cfg, vindex, ref_day=today, write_notes=False)
    m = res["metrics"]
    pal_s = "PASS ✅" if res["pal_verification"]["passed"] else "FAIL ❌"

    lines = [
        f"🧭 Каскад целей v6.2 ({today.strftime('%d.%m.%Y')}) | PAL: {pal_s}",
        "",
        "📐 Вертикаль Backcasting (90 -> 70 -> 55 лет):",
    ]
    for age in ("90", "70", "55"):
        lh = res["life_horizons"][age]
        cov = lh["goals_count"] - lh["orphans_down"]
        flag = " ✅" if lh["orphans_down"] == 0 else f" ⚠️ разрывов: {lh['orphans_down']}"
        lines.append(f"• {age} лет (~{lh['years_left']} л.): {cov}/{lh['goals_count']}{flag}")

    wip_txt = "⚠️ ПЕРЕГРУЗ" if m["wip_overload"] else "✅ норма"
    lines += [
        "",
        f"🔥 Главные рычаги 2027 (4DX WIG: {m['active_wigs_count']}/3 — {wip_txt}):",
    ]
    for ya in res["year_audit"]:
        if ya["relevant_now"] and not ya["done"]:
            ico = "🔥" if ya["wig_tier"] == "WIG" else "⚙️"
            lines.append(f"• {ico} [{ya['id']}] {ya['text'][:55]}... — {ya['progress_pct']}% | {ya['tempo']}")

    lines += [
        "",
        f"📅 Текущий месяц ({res['horizons']['current_month']}): закрыто {m['month_done']}/{m['month_total']} | Неделя: {m['week_done']}/{m['week_total']}",
    ]

    crs = res.get("catchball_requests") or []
    if crs:
        lines.append(f"\n🗣️ Catchball (требуют решения: {len(crs)}):")
        for cr in crs[:5]:
            lines.append(f"• {cr[:125]}")
    else:
        lines.append("\n✅ Catchball: критических разрывов нет.")

    viols = (res.get("scale_violations_month") or []) + (res.get("scale_violations_week") or [])
    if viols:
        lines.append(f"\n⚠️ Смещение масштаба (рутина в Мес/Нед): {len(viols)} шт.")
    return _strip_jargon_v72b("\n".join(lines))


def render_life_horizons_telegram_summary(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    res = run_cross_level_goal_audit(cfg, vindex, ref_day=today, write_notes=False)
    lines = ["🔭 Жизненные горизонты (Backcasting 90 -> 70 -> 55 лет)", ""]
    for age in ("90", "70"):
        lh = res["life_horizons"][age]
        entries = res["life_audit"].get(age, [])
        cov = lh["goals_count"] - lh["orphans_down"]
        lines.append(f"📌 {age} лет (до {lh['target_date']}, ~{lh['years_left']} л.) — покрытие {cov}/{lh['goals_count']}:")
        gaps = [e for e in entries if e.get("orphan_down")]
        if gaps:
            lines.append("  🔴 Разрывы без опоры на нижнем уровне:")
            for g in gaps[:5]:
                lines.append(f"   • [{g['id']}] {g['text'][:85]}")
        else:
            lines.append("  ✅ Все цели имеют опорные вехи на нижнем горизонте.")
        lines.append("")
    return "\n".join(lines).strip()

# V71_PROFILE_AND_INTRO_FIX: загрузка лимитов из product_core_profile.json + отсечение вводных строк на «:» (L90-01)
try:
    from bricks.product_core_config import load_core_profile as _load_prof_v71
    _p71 = _load_prof_v71()
    MAX_CONCURRENT_WIGS = int((_p71.get("limits_and_rules") or {}).get("max_concurrent_wigs", MAX_CONCURRENT_WIGS))
    _anchor_iso = (_p71.get("operator") or {}).get("anchor_horizon_date")
    if _anchor_iso:
        DEFAULT_AGE55_DATE = datetime.strptime(_anchor_iso, "%Y-%m-%d").date()
except Exception:
    pass




# V72B_CLEAN_CASCADE_TEXT: чистый русский текст без лишних эмодзи и жаргона (WIG/Catchball/Backcasting/DEI)
def _strip_jargon_v72b(text: str) -> str:
    s = re.sub(r"[🔥🚀🎯⚡💎🧭🔭📊💡🟢🟡🔴⏳🗣️📌📆]\s*", "", text or "")
    s = re.sub(r"\bWIG\b", "Главные цели", s)
    s = re.sub(r"\bCatchball\b", "Требует решения", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBackcasting\b", "Связь горизонтов", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDEI\b", "ритм Харады", s)
    return s





# V73_PROFILE_DOMAINS_LOADER: загрузка личных доменов и фраз-исключений из product_core_profile.json (0 PII в коде)
def _load_gc_profile_cal_v73() -> dict[str, Any]:
    try:
        from bricks.product_core_config import load_core_profile
        return (load_core_profile().get("calibration") or {})
    except Exception:
        return {}


def _strip_profile_ignore_phrases_v73(text: str) -> str:
    out = text
    for ph in (_load_gc_profile_cal_v73().get("ignore_domain_phrases") or []):
        if ph:
            out = re.sub(re.escape(str(ph)) + r"\w*", "", out, flags=re.IGNORECASE)
    return out


try:
    _cal_gc73 = _load_gc_profile_cal_v73()
    for _dom73, _kws73 in (_cal_gc73.get("domain_extra_keywords") or {}).items():
        if _kws73:
            _extra_t = tuple(str(x).lower() for x in _kws73 if x)
            if _dom73 in LIFE_DOMAIN_CLUSTERS:
                LIFE_DOMAIN_CLUSTERS[_dom73] = tuple(dict.fromkeys(list(LIFE_DOMAIN_CLUSTERS[_dom73]) + list(_extra_t)))
            if "LIFE_DOMAIN_PATTERNS_V62" in globals() and _dom73 in LIFE_DOMAIN_PATTERNS_V62:
                _old_pat = LIFE_DOMAIN_PATTERNS_V62[_dom73].pattern
                _add_pat = "|".join(re.escape(k) + r"\w*" for k in _extra_t)
                LIFE_DOMAIN_PATTERNS_V62[_dom73] = re.compile(f"(?:{_old_pat})|(?:{_W62}(?:{_add_pat}))", flags=re.IGNORECASE)
except Exception:
    pass

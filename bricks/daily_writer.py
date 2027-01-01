# STRICT_CONTROL_PROMPT_V1
# DAILY_PROMPT_PURITY_V2
import re
from datetime import date, timedelta
from pathlib import Path

from bricks.harada_sync import calc_harada_dei, find_harada_path
from bricks.prompt_loader import PromptBundle
from lego_core import (
    DAYS_RU,
    FENCE,
    GROUP_ORDER,
    PRIORITY_ORDER,
    WIKILINK_RE,
    Config,
    EveningJournalOutput,
    FullVaultIndex,
    ReflectionOutput,
    TaskItem,
    _ru_stem_sig,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    find_outside_fences,
    find_section_end,
    is_near_duplicate_task,
    log,
    lowercase_leading_word,
    norm_dedup_key,
    norm_key,
    parse_note_date,
    split_frontmatter,
)

from bricks.savchuka_and_sanitizer import is_unreadable_or_code_line, sanitize_human_text

PLACEHOLDER_LINE_RE = re.compile(
    r"^[ \t]*[\*_]*\(?[ \t]*Сюда вставляется надиктованный итог дня[ \t]*\)?[\*_]*[ \t]*$",
    flags=re.IGNORECASE,
)
SECTION_HEADING_LINE_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+.*Вечерняя рефлексия.*$", flags=re.IGNORECASE)
PRIORITY_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+.*Приоритетные задачи на сегодня.*$", flags=re.IGNORECASE)
JOURNAL_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+.*Журнал результатов дня.*$", flags=re.IGNORECASE)
TASK_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[([ xX-])\]\s*(.*)$")
CHECKBOX_PREFIX_RE = re.compile(r"^(?:[-*•–]\s*)?\[[ xX/\-]\]\s*")
DATE_EXTRACT_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
DUE_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


_DW_P = chr(124)


def _dw_alt(parts: list[str]) -> str:
    return "(?:" + _DW_P.join(parts) + ")"


_FIN_REAL_CUE_RE = re.compile(
    _dw_alt([
        r"\d\s*(?:руб\.?" + _DW_P + r"р\." + _DW_P + r"₽)",
        r"финанс\w*", r"бюджет\w*", r"зарплат\w*", r"аванс\w*", r"пенси\w*",
        r"налог\w*", r"расход\w*", r"доход\w*", r"оплат\w*", r"потрат\w*",
        r"долг\w*", r"кредит\w*", r"инвест\w*", r"резерв\w*", r"кэшбэк\w*",
        r"квитанц\w*", r"коммунальн\w*", r"нриц\b", r"рир\b", r"жкх\b",
        r"алимент\w*", r"карт[ауые]\b", r"банк\w*", r"сч[её]т\w*", r"чек\w*",
        r"касс[ауеы]\b", r"выплат\w*", r"преми\w*", r"перевод\w*",
        r"импульсивн\w*\s+трат", r"разблокировк\w*\s+карт",
    ]),
    flags=re.IGNORECASE,
)
_CLEANING_ROUTINE_RE = re.compile(
    _dw_alt([
        r"уборк\w*", r"промыт\w*\s+(?:все\s+)?пол", r"помыт\w*\s+пол",
        r"протерт\w*\s+пыль", r"промыт\w*\s+унитаз", r"пропылесос\w*",
        r"стирк\w*", r"помыл\w*\s+посуд",
    ]),
    flags=re.IGNORECASE,
)

SUMMARY_THEME_SPECS = (
    ("Архитектор", re.compile(_dw_alt(["архитектор", r"1\s*млрд", "vps", "claude", "github", "youtube", "транскрибатор", "порошин", "obsidian", "gemini", "нейросет", "ассистент", r"бот\b", "партнерск", "автоматизац", "lego", "cloudflare", "telegram", "скрипт", "кубик"]), flags=re.IGNORECASE)),
    ("ПЗГО", re.compile(_dw_alt(["пзго", "денисов", "останин", "покатаев", "мартынюк", "вознюк", "могиленских", "должностн", "совещан", "дежурн", "завод", "егрюл", "егрип", "уральское горное", "лаптев", "мухорин", r"уик\b", "шайхинуров", "мозгалев"]), flags=re.IGNORECASE)),
    ("Право", re.compile(_dw_alt(["претенз", r"иск\b", "истц", "ответчик", r"суд\w*", "жалоб", "ходатайств", "харьков", "самоцвет", "прожиточн", "пристав", "фссп", "гуфссп", "договор", "соглашен", "банкротств", "юрид", "исполнительн", "бербич", "балбашов", "субсиди", "верховн", "прокурор", r"гк\s*рф", "апелляц", r"гражданск\w*\s+дел", r"ип\s*№?\s*\d", "постановлен"]), flags=re.IGNORECASE)),
    ("Машина", re.compile(_dw_alt(["машин", "аккор", r"масл\w*", "бенз", "заправ", "пробег", "линз", "мойк", "шин", "колес", "бампер", "печк", "тормоз", "глушител", "шистов", "спектр", "автосервис", "двигател", "домкрат", r"фильтр\w*"]), flags=re.IGNORECASE)),
    ("Мой дом", re.compile(_dw_alt(["мой дом", "моего дома", "тарас", "шкант", "доск", "саморез", "каток", "участ", "стройк", "ганта", "подвал", "ворот", "террас", "пила", "циркуляр", "фрезер", "клей", "titan", "крыш", "веранд", "савчук", "шуруповерт", "отопител", "теплов"]), flags=re.IGNORECASE)),
    ("Финансы", re.compile(_dw_alt(["финанс", "бюджет", "зарплат", "аванс", "преми", "выплат", "налог", "расход", "доход", "оплат", r"аренд\w*\s+квартир", r"оплат\w*\s+за\s+проживан", "долг", "инвест", r"счет\b", r"счёт\b", "пенсион", "пенси", "коммунальн", "нриц", r"рир\b", "квитанц", "алимент", r"карт[ауые]\b", "банк", "кэшбэк"]), flags=re.IGNORECASE)),
    ("Тело и режим", re.compile(_dw_alt([r"подъ[её]м", r"сон\b", r"сны\b", "ритм", "тренир", "планк", "здоров", "самочувств", "проростк", "годжи", r"душ\b", "отжиман", "подтягиван", "neuronation", "уборк", "протерт", "пыль", "стирк", "гимнастик"]), flags=re.IGNORECASE)),
    ("Окружение и семья", re.compile(_dw_alt([r"маш[аеиу]", r"сев[аеиу]", "тимур", "катерин", "олег", "ивлев", "татьян", "поздрав", "день рожд", "вечеринк", "фарфор", "логопед", "семь", "ребенок", "таланкин"]), flags=re.IGNORECASE)),
    ("Покупки", re.compile(_dw_alt([r"потребност\w*\s+в\s+приобретен", "заказать", "купить", "приобрести", "инжир", "озон", "вайлдберриз", "wildberries", "маркетплейс"]), flags=re.IGNORECASE)),
)
SUMMARY_THEME_ORDER = {name: idx for idx, (name, _) in enumerate(SUMMARY_THEME_SPECS)}
SUMMARY_THEME_ORDER["Прочее"] = len(SUMMARY_THEME_SPECS)
THEME_HEADER_RE = re.compile(r"^\*\*(?:\[\[[^\]|]+\|)?([^*:\]]+?)(?:\]\])?\*\*:?\s*$")
THEME_WIKILINK_LABELS = {
    "Архитектор": "[[Архитектор]]",
    "ПЗГО": "[[ПЗГО]]",
    "Право": "[[Мои правовые и судебные дела|Право]]",
    "Машина": "[[машин|Машина]]",
    "Мой дом": "[[Мой дом]]",
    "Финансы": "[[Финансовый учет]]",
    "Тело и режим": "[[Физическое тело|Тело и режим]]",
    "Покупки": "[[Потребности в приобретении]]",
}


def _detect_summary_theme(text: str, raw_hint: str = "") -> str:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    has_fin_cue = bool(_FIN_REAL_CUE_RE.search(plain))
    is_cleaning = bool(_CLEANING_ROUTINE_RE.search(plain)) and not has_fin_cue
    if is_cleaning:
        return "Тело и режим"

    h = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), raw_hint or ""))
    if h in ("право и суды", "суды и право", "суды", "юридическое", "правовые дела"):
        return "Право"
    for name, _ in SUMMARY_THEME_SPECS:
        if h and (h == norm_key(name) or norm_key(name) in h):
            if name == "Финансы" and not has_fin_cue:
                break
            return name

    best_name, best_score = "Прочее", 0
    for name, rx in SUMMARY_THEME_SPECS:
        if name == "Финансы" and not has_fin_cue:
            continue
        score = len(rx.findall(plain))
        if score > best_score:
            best_name, best_score = name, score
    return best_name


def _group_paragraphs_by_theme(items: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    buckets: dict[str, list[str]] = {}
    seen_global: set[str] = set()
    for raw_theme, para in items:
        p = (para or "").strip()
        if not p:
            continue
        dk = norm_dedup_key(p)
        if not dk or dk in seen_global:
            continue
        seen_global.add(dk)
        th = _detect_summary_theme(p, raw_hint=raw_theme)
        buckets.setdefault(th, []).append(p)
    return [(th, buckets[th]) for th in sorted(buckets.keys(), key=lambda x: SUMMARY_THEME_ORDER.get(x, 99))]


def _render_themed_summary(themed_groups: list[tuple[str, list[str]]], vindex: FullVaultIndex | None = None) -> str:
    blocks: list[str] = []
    for th, paras in themed_groups:
        clean_p = [p.strip() for p in paras if p and p.strip()]
        if clean_p:
            raw_lbl = THEME_WIKILINK_LABELS.get(th, th)
            disp_th = vindex.reconcile_wikilinks(raw_lbl) if vindex is not None else th
            blocks.append(f"**{disp_th}**:\n" + "\n".join(clean_p))
    return "\n\n".join(blocks).strip()


def _parse_existing_summary_to_items(existing_body: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    cur_theme = ""
    for raw_ln in (existing_body or "").splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        hm = THEME_HEADER_RE.match(s)
        if hm:
            cur_theme = hm.group(1).strip()
            continue
        items.append((cur_theme, s))
    return items


def _merge_themed_summary(existing_body: str, new_themed: list[tuple[str, list[str]]], vindex: FullVaultIndex | None = None) -> str:
    combined = _parse_existing_summary_to_items(existing_body)
    for th, paras in new_themed:
        for p in paras:
            combined.append((th, p))
    return _render_themed_summary(_group_paragraphs_by_theme(combined), vindex=vindex)


def restructure_daily_summary_by_theme(note_path: Path, vindex: FullVaultIndex = None) -> tuple[bool, dict[str, int]]:
    if not note_path.exists():
        return False, {}
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    sum_re = re.compile(r"^(?P<hashes>#{3,6})[ \t]+.*Итоги и мысли.*$", flags=re.IGNORECASE)
    sec = find_outside_fences(raw, sum_re)
    if not sec:
        return False, {}
    _, h_end, m = sec
    s_end = find_section_end(raw, h_end, len(m.group("hashes")))
    old_body = raw[h_end:s_end].strip()
    if not old_body:
        return False, {}
    items = _parse_existing_summary_to_items(old_body)
    grouped = _group_paragraphs_by_theme([(th, p) for th, p in items])
    new_body = _render_themed_summary(grouped, vindex=vindex)
    if new_body == old_body:
        return False, {th: len(ps) for th, ps in grouped}
    backup_file(note_path, tag="theme_summary")
    after = raw[s_end:].lstrip("\r\n")
    updated = raw[:h_end].rstrip() + "\n" + new_body + (("\n\n" + after) if after else "\n")
    atomic_write_text(note_path, updated)
    return True, {th: len(ps) for th, ps in grouped}


JOURNAL_FIELD_MAP = (
    ("win_of_day", "Победа дня"),
    ("architect_progress", "Что сделано в «Архитектор»"),
    ("wellbeing_score", "Самочувствие (1-10)"),
    ("deviations_and_gratitude", "Отклонения и за что можно их благодарить"),
    ("prep_for_tomorrow", "Подготовка на завтра"),
)


def build_daily_prompt(
    vault_context: str,
    prompts: PromptBundle | None = None,
    extra_context_blocks: list[str] | None = None,
) -> str:
    sections: list[str] = []
    if prompts and prompts.global_system.strip():
        sections.append(prompts.global_system.strip())
    if prompts and prompts.audio_transcription_prompt.strip():
        sections.append("### Правила транскрибирования аудио и разбора медиа:\n" + prompts.audio_transcription_prompt.strip())
    if prompts and prompts.daily_prompt.strip():
        sections.append("### Правила вечерней рефлексии:\n" + prompts.daily_prompt.strip())
    if prompts and prompts.document_actions_prompt.strip():
        sections.append("### Правила извлечения действий из документов:\n" + prompts.document_actions_prompt.strip())
    if prompts and prompts.disambiguation_rules:
        sections.append(
            "### Правила различения тезок (строго проверяй контекст; при сомнении не ставь ссылку):\n"
            + "\n".join(f"- {r}" for r in prompts.disambiguation_rules)
        )
    user_block = "\n\n".join(sections) if sections else (
        "Ты - личный системный редактор и стратег вечерней рефлексии в Obsidian для основателя компании «Архитектор» ($1 млрд)."
    )
    extras = "\n\n".join(b for b in (extra_context_blocks or []) if b and b.strip())
    extras_part = ("\n\n" + extras) if extras else ""
    return f"""
{user_block}

{vault_context}{extras_part}

Обязательный технический контракт JSON ReflectionOutput:
1. НИКОГДА не используй длинное тире (только короткий дефис " - ") и НИКОГДА не ставь двойное двоеточие.
2. После двоеточия текст всегда начинай со строчной буквы (кроме имен собственных и заглавных аббревиатур).
3. НЕ включай дословную расшифровку голосовых.
4. ЗАПРЕЩЕНО придумывать кликабельные ссылки и новые ветки вне каталога выше (исключение - только даты и периоды планирования).
5. Поле day_journal в дневных сообщениях оставляй пустым (полный «Журнал результатов дня» оформляется поздно вечером отдельной сборкой).
6. В task_groups раскладывай задачи строго по горизонтам и при наличии конкретного времени указывай due_time="ЧЧ:ММ":
   - конкретный день -> group_kind="specific_date", target_date="дд.мм.гггг", group_title="На [[дд.мм.гггг]]";
   - неделя без даты -> group_kind="week", target_date="", group_title="На [[неделя с дд.мм.гггг по дд.мм.гггг]]";
   - месяц без даты -> group_kind="month", target_date="", group_title="На [[План на <месяц> <год>]]";
   - год без даты -> group_kind="year", target_date="", group_title="На [[План на <год> год]]";
   - сегодня вечером -> group_kind="today_evening", target_date="", group_title="На вечер сегодняшнего дня";
   - бессрочный проект / идея -> group_kind="project" или "ideas", target_date="".
7. В completed_items добавляй точные item_id (D/W/H) из списка открытых пунктов выше, если автор сообщил об их выполнении (confidence="high" только при прямом подтверждении).
8. В domain_entries добавляй ВСЕ факты, подходящие под древовидные профильные и дочерние заметки (сны -> dreams, упражнения -> node_отжимание/node_планк и т.д., дом -> node_пол/node_зал и т.д., оплаты -> node_коммунальные_платежи, счетчики -> савчука). УНИВЕРСАЛЬНАЯ ЧИСТОТА ВКЛАДОК: для КАЖДОЙ вкладки извлекай строго ТОЛЬКО ее узкий факт в ее действующем формате (если в речи несколько тем - делай отдельные DomainEntry), без префикса имени вкладки и БЕЗ Кайдзен/SDCA-выводов.
9а. ЗАПРЕТ СМЫСЛОВЫХ ДУБЛЕЙ ЗАДАЧ: перед добавлением задачи в task_groups обязательно проверь список УЖЕ запланированных задач на сегодня и завтра ниже. Если задача про то же реальное действие уже существует (даже другими словами - например, вручение мяса сотрудникам и вручение мяса смене, забор дизельного отопителя и выкуп тепловой пушки), НЕ создавай вторую параллельную задачу.
9. ДЕКОМПОЗИЦИЯ ЗАДАЧ: категорически запрещено склеивать 2 и более последовательных действия в одну строку (например "доехать, долить и поехать к мастеру"). Всегда разбивай последовательность на атомарные проверяемые шаги в substeps!
10. ЖИЗНЕННЫЙ ЦИКЛ ЗАДАЧ (lifecycle_updates): если автор сообщил о промежуточном шаге/причине переноса -> action="progress" (статус [/]); поставил на контроль -> action="put_on_control"; снял с контроля -> action="remove_from_control"; отложил -> action="pause" с condition; снял с паузы -> action="resume" с target_date/due_time. СТРОГИЙ КОНТРОЛЬ: action='remove_from_control' разрешен ИСКЛЮЧИТЕЛЬНО при прямой команде оператора снять дело с контроля (explicit_operator_command=True + точная цитата в operator_command_quote); если дело просто выполнено/проверено без команды снятия - используй ТОЛЬКО action='progress'.
11. ГРУППИРОВКА ИТОГОВ ПО ТЕМАМ (themed_summary): ВСЕ абзацы «Итоги и мысли» обязательно раскладывай по темам в themed_summary (Архитектор, ПЗГО, Право, Машина, Мой дом, Финансы, Тело и режим, Окружение и семья, Прочее), не смешивая разные темы в одном блоке.
13. ПРИЗМА КАЙДЗЕН (ОБЯЗАТЕЛЬНО): пропускай КАЖДОЕ событие, задачу и сбой через Кайдзен-планирование (PDCA): в goal_alignment фиксируй измеримый сдвиг (+1%), конкретную потерю времени/энергии/денег (Муда/Мура/Мури) с корневой причиной по «5 Почему» и системный барьер против повторения (Пока-ёкэ); в insights закрепляй рабочие стандарты (SDCA); сложные задачи дроби на минимальные атомарные микрошаги в substeps. Строго сверяй направления, объекты, имена и цифры с themed_summary (не подменяй ПЗГО на Тарасково и т.п.) и НИКОГДА не копируй Кайдзен/SDCA-выводы в domain_entries.
14. АЛГОРИТМ ИСЧЕРПЫВАЮЩИХ ОТВЕТОВ (needs_deep_answer): если поступили фото вопросов, список вопросов с голосовыми разъяснениями, PDF для анализа или запрос на статистику/аналитику/исчерпывающий ответ - ставь needs_deep_answer=True и сформулируй deep_answer_topic.
12. СПРАВОЧНЫЕ ЗАПРОСЫ И ФОТО СПИДОМЕТРА: если автор спрашивает адрес, телефон или данные персонажа - заполни lookup_query (и is_pure_query=True, если это чистый запрос без событий дня). Если приложено фото приборной панели/спидометра - обязательно считай пробег (км), запас хода, температуру, возьми дату снимка в entry_date и запиши пробег в машин.md (hub_car), а при контексте заправки (литры, АЗС, сумма) - также в Бенз.md (node_бенз).
""".strip()


def build_evening_journal_prompt(
    day_str: str,
    vault_context: str,
    prompts: PromptBundle | None = None,
) -> str:
    base = (prompts.global_system if prompts else "").strip() or (
        "Ты - личный системный архитектор и стратег основателя компании «Архитектор» ($1 млрд)."
    )
    return f"""
{base}

{vault_context}

Задача: сформировать финальный вечерний «Журнал результатов дня» за {day_str} на основе всей собранной за день карточки.
Строгие правила JSON EveningJournalOutput:
1. НИКОГДА не дублируй один и тот же факт в разных полях! Если событие (например перенос чата) указано в win_of_day, НЕ переписывай его повторно в themed_results и architect_progress.
2. В themed_results разноси все значимые итоги дня по темам/задачам строго по убыванию важности для целей на 55 лет и компании на $1 млрд (importance_rank=1 для максимального рычага, далее 2, 3...).
3. В architect_progress укажи только уникальные шаги именно по «Архитектору» (по убыванию важности), не дублируя win_of_day.
4. Поле wellbeing_score заполняй ТОЛЬКО если в дневнике дня есть реальные факты о самочувствии, сне или нагрузке.
5. В prep_for_tomorrow дай 1-3 главных шага подготовки на завтра по убыванию важности (самый главный - первым).
6. Без длинных тире, без двойных двоеточий, после двоеточия со строчной буквы.
7. ПРИЗМА КАЙДЗЕН: в deviations_and_gratitude вскрывай первопричину потери (Муда/Мура/Мури, 5 Почему) и конкретную защиту от ошибки (Пока-ёкэ), а в prep_for_tomorrow давай минимальные безболезненные шаги запуска завтрашнего стандарта.
""".strip()


TOMORROW_FOOTER_RE = re.compile(r"(?:\r?\n)*^Завтра[ \t]+\[\[\d{2}\.\d{2}\.\d{4}\]\][ \t]*$", flags=re.MULTILINE)
TOMORROW_DV_RE = re.compile(r"(?:\r?\n)*" + re.escape(FENCE) + r"dataviewjs\r?\n// tomorrow-nav-footer[\s\S]*?" + re.escape(FENCE) + r"[ \t]*$")


def _strip_tomorrow_footer(text: str) -> str:
    cleaned = TOMORROW_DV_RE.sub("", text)
    cleaned = TOMORROW_FOOTER_RE.sub("", cleaned)
    return cleaned.rstrip()


def _ensure_tomorrow_footer(text: str, day: date, date_fmt: str) -> str:
    tom_str = (day + timedelta(days=1)).strftime(date_fmt)
    base = _strip_tomorrow_footer(text)
    return f"{base}\n\nЗавтра [[{tom_str}]]\n"


def render_daily_template(cfg: Config, day: date) -> str:
    day_iso = day.isoformat()
    day_fmt = day.strftime(cfg.date_format)
    day_ru = DAYS_RU[day.weekday()]
    if cfg.daily_template_path.exists():
        raw = cfg.daily_template_path.read_text(encoding="utf-8-sig", errors="ignore")
        out_lines, in_fence = [], False
        for line in raw.splitlines(keepends=True):
            if line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                out_lines.append(line)
                continue
            if not in_fence:
                line = (
                    line.replace("{{date:YYYY-MM-DD}}", day_iso)
                    .replace("{{date:DD.MM.YYYY}}", day_fmt)
                    .replace("{{date:dddd}}", day_ru)
                    .replace("{{date}}", day_iso)
                )
            out_lines.append(line)
        log.info("Применен шаблон дня: %s", cfg.daily_template_path.name)
        return _ensure_tomorrow_footer("".join(out_lines), day, cfg.date_format)
    log.warning("Шаблон %s не найден - использую базовую шапку.", cfg.daily_template_path)
    return (
        f"---\ndate: {day_iso}\nday_of_week: {day_ru}\ntags:\n  - daily-note\n---\n\n"
        "## 📌 Приоритетные задачи на сегодня\n- [ ] \n---\n"
        "## 📝 Журнал результатов дня\n- **Победа дня**: \n- **Что сделано в «Архитектор»**: \n"
        "- **Самочувствие (1-10)**: \n- **Отклонения и за что можно их благодарить**: \n- **Подготовка на завтра**: \n\n"
        "## 🎙️ Вечерняя рефлексия\n*(Сюда вставляется надиктованный итог дня)*\n"
    )


def _polish(text: str, vindex: FullVaultIndex, proper_nouns: set[str] | None, linker=None) -> str:
    cleaned = sanitize_human_text(clean_typography(text))
    linked = linker.link_text(cleaned) if linker is not None else cleaned
    return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)


def _normalize_due_time(raw_time: str) -> str:
    m = DUE_TIME_RE.match((raw_time or "").strip())
    if not m:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def format_task_line(item: TaskItem, vindex: FullVaultIndex, proper_nouns: set[str] | None = None, linker=None) -> str:
    text = CHECKBOX_PREFIX_RE.sub("", _polish(item.text, vindex, proper_nouns, linker=linker)).strip()
    text = lowercase_leading_word(text, extra_proper=proper_nouns)
    hhmm = _normalize_due_time(getattr(item, "due_time", ""))
    if hhmm and "⏰" not in text:
        text = f"⏰ {hhmm} {text}"
    sphere = vindex.reconcile_wikilinks(clean_typography(item.sphere)).strip().rstrip(":")
    if sphere.lower() == "[[машин]]":
        sphere = "[[машин|Машина]]"
    if sphere:
        sp_plain = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), sphere))
        head = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text[: len(sphere) + 15]))
        if sp_plain and not head.startswith(sp_plain):
            return enforce_lowercase_after_colon(f"- [ ] {sphere}: {text}", extra_proper=proper_nouns)
    return enforce_lowercase_after_colon(f"- [ ] {text}", extra_proper=proper_nouns)


def format_task_lines(item: TaskItem, vindex: FullVaultIndex, proper_nouns: set[str] | None = None, linker=None) -> list[str]:
    head = format_task_line(item, vindex, proper_nouns, linker=linker)
    raw_subs = [s for s in (getattr(item, 'substeps', None) or []) if s and s.strip()]
    if len(raw_subs) < 2:
        return [head]
    out = [head]
    seen_sub: set[str] = set()
    for sub in raw_subs:
        st = CHECKBOX_PREFIX_RE.sub("", _polish(sub, vindex, proper_nouns, linker=linker)).strip()
        st = lowercase_leading_word(st, extra_proper=proper_nouns)
        dk = norm_dedup_key(st)
        if st and dk and dk not in seen_sub:
            seen_sub.add(dk)
            out.append(enforce_lowercase_after_colon(f"\t- [ ] {st}", extra_proper=proper_nouns))
    return out


def normalize_reflection_output(
    out: ReflectionOutput,
    vindex: FullVaultIndex,
    proper_nouns: set[str] | None = None,
    date_fmt: str = "%d.%m.%Y",
    linker=None,
) -> dict:
    raw_themed_pairs: list[tuple[str, str]] = []
    for blk in (getattr(out, "themed_summary", None) or []):
        for p in (blk.paragraphs or []):
            if p and p.strip():
                raw_themed_pairs.append((blk.theme or "", _polish(p, vindex, proper_nouns, linker=linker)))
    for p in (out.summary_paragraphs or []):
        if p and p.strip():
            raw_themed_pairs.append(("", _polish(p, vindex, proper_nouns, linker=linker)))
    themed_groups = _group_paragraphs_by_theme(raw_themed_pairs)
    paragraphs = [p for _, ps in themed_groups for p in ps]
    goals = [_polish(g, vindex, proper_nouns, linker=linker).lstrip("-•*– ").strip() for g in out.goal_alignment if g and g.strip()]
    insights = [_polish(i, vindex, proper_nouns, linker=linker).lstrip("-•*– ").strip() for i in out.insights if i and i.strip()]

    journal: dict[str, str] = {}
    for attr, _ in JOURNAL_FIELD_MAP:
        val = (getattr(out.day_journal, attr, "") or "").strip()
        if val:
            journal[attr] = lowercase_leading_word(_polish(val, vindex, proper_nouns, linker=linker), extra_proper=proper_nouns)

    merged: dict[str, list[str]] = {}
    meta: list[tuple[str, str, str, str]] = []
    for grp in sorted(out.task_groups, key=lambda g: GROUP_ORDER.get(g.group_kind, 99)):
        title = _polish(grp.group_title, vindex, proper_nouns).rstrip(":").strip()
        t_date = (grp.target_date or "").strip()
        if not t_date and grp.group_kind == "specific_date":
            m_d = DATE_EXTRACT_RE.search(title)
            if m_d:
                t_date = m_d.group(1)
        if grp.group_kind == "specific_date" and t_date and parse_note_date(t_date, date_fmt):
            title = f"На [[{t_date}]]"
        if not grp.tasks or not title:
            continue
        lines: list[str] = []
        for t in sorted(grp.tasks, key=lambda t: PRIORITY_ORDER.get(t.priority, 1)):
            if t.text.strip():
                lines.extend(format_task_lines(t, vindex, proper_nouns, linker=linker))
        if not lines:
            continue
        tk = norm_key(title)
        if tk not in merged:
            merged[tk] = []
            meta.append((tk, title, grp.group_kind, t_date))
        merged[tk].extend(lines)

    groups: list[tuple[str, str, str, list[str]]] = []
    for tk, display_title, gkind, t_date in meta:
        seen: set[str] = set()
        deduped = []
        for line in merged[tk]:
            dk = norm_dedup_key(line)
            if dk and dk not in seen:
                seen.add(dk)
                deduped.append(line)
        if deduped:
            groups.append((gkind, display_title, t_date, deduped))

    return {"paragraphs": paragraphs, "themed_paragraphs": themed_groups, "day_journal": journal, "goal_alignment": goals, "insights": insights, "task_groups": groups}


def _is_duplicate_fact(candidate: str, seen_texts: list[str]) -> bool:
    dk = norm_dedup_key(candidate)
    if not dk:
        return True
    cand_stems = {st for st in _ru_stem_sig(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), candidate)) if len(st) >= 4}
    for prev in seen_texts:
        pdk = norm_dedup_key(prev)
        if dk == pdk or (len(dk) >= 12 and (dk in pdk or pdk in dk)):
            return True
        if cand_stems:
            prev_stems = {st for st in _ru_stem_sig(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), prev)) if len(st) >= 4}
            if prev_stems:
                overlap = len(cand_stems & prev_stems) / min(len(cand_stems), len(prev_stems))
                if overlap >= 0.6:
                    return True
    return False


def render_evening_journal_markdown(
    out: EveningJournalOutput,
    vindex: FullVaultIndex,
    proper_nouns: set[str] | None = None,
    linker=None,
) -> str:
    seen_facts: list[str] = []

    def pol(s: str) -> str:
        return lowercase_leading_word(_polish(s, vindex, proper_nouns, linker=linker).lstrip("-•*– ").strip(), extra_proper=proper_nouns)

    win = pol(out.win_of_day) if out.win_of_day and out.win_of_day.strip() else ""
    if win:
        seen_facts.append(win)

    # Темы и задачи дня по возрастанию importance_rank (1 -> макс. важность для целей)
    themed_lines: list[str] = []
    for item in sorted(out.themed_results, key=lambda x: x.importance_rank):
        summary = pol(item.summary) if item.summary and item.summary.strip() else ""
        if not summary or _is_duplicate_fact(summary, seen_facts):
            continue
        seen_facts.append(summary)
        theme = _polish(item.theme, vindex, proper_nouns, linker=linker).strip().rstrip(":") if item.theme else ""
        if theme.lower() == "[[машин]]":
            theme = "[[машин|Машина]]"
        if theme:
            themed_lines.append(enforce_lowercase_after_colon(f"  - {theme}: {summary}", extra_proper=proper_nouns))
        else:
            themed_lines.append(f"  - {summary}")

    arch_lines: list[str] = []
    for raw_a in out.architect_progress:
        val = pol(raw_a) if raw_a and raw_a.strip() else ""
        if not val or _is_duplicate_fact(val, seen_facts):
            continue
        seen_facts.append(val)
        arch_lines.append(val)

    wellbeing = pol(out.wellbeing_score) if out.wellbeing_score and out.wellbeing_score.strip() else ""
    deviations = pol(out.deviations_and_gratitude) if out.deviations_and_gratitude and out.deviations_and_gratitude.strip() else ""

    prep_items: list[str] = []
    for raw_p in out.prep_for_tomorrow:
        val = pol(raw_p) if raw_p and raw_p.strip() else ""
        if val and not _is_duplicate_fact(val, prep_items):
            prep_items.append(val)

    lines: list[str] = [f"- **Победа дня**: {win}".rstrip()]
    lines.extend(themed_lines)

    if len(arch_lines) == 1:
        lines.append(f"- **Что сделано в «Архитектор»**: {arch_lines[0]}")
    elif len(arch_lines) > 1:
        lines.append("- **Что сделано в «Архитектор»**:")
        for al in arch_lines:
            lines.append(f"  - {al}")
    else:
        lines.append("- **Что сделано в «Архитектор»**: ")

    lines.append(f"- **Самочувствие (1-10)**: {wellbeing}".rstrip() if wellbeing else "- **Самочувствие (1-10)**: ")
    lines.append(
        f"- **Отклонения и за что можно их благодарить**: {deviations}".rstrip()
        if deviations
        else "- **Отклонения и за что можно их благодарить**: "
    )

    if prep_items:
        lines.append(f"- **Подготовка на завтра**: {prep_items[0]}")
        for extra_p in prep_items[1:]:
            lines.append(f"  - {extra_p}")
    else:
        lines.append("- **Подготовка на завтра**: ")

    return "\n".join(lines)


def write_evening_journal(cfg: Config, note_path: Path, day: date, journal_md: str) -> None:
    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if not original.strip():
        original = render_daily_template(cfg, day)
    else:
        backup_file(note_path, tag="journal")

    sec = find_outside_fences(original, JOURNAL_HEADING_RE)
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(original, h_end, len(m.group("hashes")))
        after = original[s_end:].lstrip("\r\n")
        updated = original[:h_end].rstrip() + "\n" + journal_md.strip() + (("\n\n" + after) if after else "\n")
    else:
        updated = original.rstrip() + "\n\n## 📝 Журнал результатов дня\n" + journal_md.strip() + "\n"
    atomic_write_text(note_path, updated)



PRIORITY_CAT_HEADER_RE = re.compile(r"^\*\*(?:\[\[[^\]|]+\|)?([^*:\]]+?)(?:\]\])?\*\*:?\s*$")
PRIORITY_TIME_RE = re.compile(r"⏰\s*([01]?\d|2[0-3]):([0-5]\d)")


def _detect_priority_category(task_line: str) -> str:
    plain = CHECKBOX_PREFIX_RE.sub("", task_line).strip()
    m_sp = re.match(r"^([^:]{2,45}):\s+", plain)
    if m_sp:
        sp_raw = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), m_sp.group(1)).strip()
        sp_nk = norm_key(sp_raw)
        if "пзго" in sp_nk:
            return "ПЗГО"
        if "архитектор" in sp_nk:
            return "Архитектор"
        if "машин" in sp_nk or "авто" in sp_nk:
            return "Машина"
        if "мой дом" in sp_nk or "дом" == sp_nk:
            return "Мой дом"
        if "финанс" in sp_nk:
            return "Финансы"
        if "прав" in sp_nk or "суд" in sp_nk:
            return "Право"
        if "тело" in sp_nk or "здоров" in sp_nk:
            return "Тело и режим"
        if "семь" in sp_nk or "окружен" in sp_nk:
            return "Окружение и семья"
        if "потребност" in sp_nk or "приобретен" in sp_nk or "покупк" in sp_nk:
            return "Покупки"
    return _detect_summary_theme(plain)


# V81_BLOCK_SEMANTIC_DEDUP: блочная дедупликация Приоритетных задач (заголовок + подшаги) с защитой разных людей и сумм
_PIPE_V81 = chr(124)
_STOP_V81 = {
    "сегодня", "завтра", "утром", "вечером", "днем", "около", "после", "перед",
    "через", "чтобы", "также", "будет", "нужно", "надо", "имени", "очень",
    "просто", "только", "возможно", "возможная", "своего", "свои", "своих",
}
_SURNAME_EXCL_V81 = {
    "нового", "новым", "новому", "новой", "половины", "машины", "основной",
    "тепловой", "дизельной", "подарочной", "остальной", "квартиры", "рабочей",
    "третьей", "второй", "первой", "прошлой", "текущей", "ближайшей",
}
_NON_PERSON_WL_V81 = {
    "пзго", "архитектор", "мой дом", "финансовый учет", "машин", "машина", "бенз",
    "подарки", "стол", "подвал", "тарасково", "савчука", "отопител", "долг", "долги",
    "купить", "ошибк", "gemini", "скуд", "аудитори", "правовые и судебные дела",
    "потребности в приобретении", "требуется сделать в машине", "академия развития",
    "упражнения", "advance", "алгоритм", "инструкции", "заказы", "веранд", "веранда",
}
_SURNAME_END_RE_V81 = re.compile(
    r"^[А-ЯЁ][а-яё]{4,}(?:ова" + _PIPE_V81 + r"овой" + _PIPE_V81 + r"ову" + _PIPE_V81 + r"овым" + _PIPE_V81
    + r"ева" + _PIPE_V81 + r"евой" + _PIPE_V81 + r"еву" + _PIPE_V81 + r"евым" + _PIPE_V81
    + r"ина" + _PIPE_V81 + r"иной" + _PIPE_V81 + r"ину" + _PIPE_V81 + r"иным" + _PIPE_V81
    + r"ских" + _PIPE_V81 + r"цкий" + _PIPE_V81 + r"цкая" + _PIPE_V81 + r"цкой)$"
)
_MONEY_RE_V81 = re.compile(
    r"\b(\d[\d\s]{1,8}(?:[.,]\d{1,2})?)\s*(?:руб\.?" + _PIPE_V81 + r"р\." + _PIPE_V81 + r"₽)",
    flags=re.IGNORECASE,
)
_SRC_DATE_RE_V81 = re.compile(r"\(из\s+(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\)", flags=re.IGNORECASE)
_HEATER_SYN_RE_V81 = re.compile(r"\bтеплов\w*\s+пушк\w*\b", flags=re.IGNORECASE)


def _simple_ru_stem_v81(word: str) -> str:
    w = (word or "").lower().replace("ё", "е")
    if len(w) <= 3:
        return w
    for suf in (
        "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими",
        "овать", "евать", "аться", "яться", "иться", "еться",
        "ться", "вать", "ить", "ать", "ять", "еть", "уть",
        "иям", "иях", "ией", "ием", "ою", "ею",
        "ом", "ем", "ам", "ям", "ах", "ях", "ов", "ев", "ей", "ой", "ий", "ый",
        "ую", "юю", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ым", "им",
        "а", "я", "у", "ю", "е", "и", "ы", "о", "ь",
    ):
        if w.endswith(suf) and (len(w) - len(suf)) >= 3:
            return w[: -len(suf)]
    return w


def _extract_people_stems_v81(blk_text: str) -> set[str]:
    people: set[str] = set()
    for m in WIKILINK_RE.finditer(blk_text or ""):
        tgt = (m.group(1) or "").split("/")[-1].strip()
        disp = (m.group(2) or tgt).strip()
        low_t = tgt.lower()
        if low_t in _NON_PERSON_WL_V81 or disp.lower() in _NON_PERSON_WL_V81:
            continue
        if re.match(r"^[А-ЯЁ][а-яё]{2,}$", tgt) and (
            _SURNAME_END_RE_V81.match(disp)
            or _SURNAME_END_RE_V81.match(tgt)
            or low_t in ("олег", "катерин", "маш", "маша", "сева", "тимур", "наталь", "наталья", "останин", "таланкин", "шистов", "федоров", "чулков")
        ):
            people.add(low_t.replace("ё", "е")[:7])
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), blk_text or "")
    for w in re.findall(r"[А-ЯЁ][а-яё]{4,}", plain):
        wl = w.lower()
        if wl in _SURNAME_EXCL_V81 or wl in _NON_PERSON_WL_V81:
            continue
        if _SURNAME_END_RE_V81.match(w):
            people.add(wl.replace("ё", "е")[:7])
    return people


def _line_content_stems_v81(line: str, people_stems: set[str]) -> set[str]:
    s = CHECKBOX_PREFIX_RE.sub("", (line or "").strip()).strip()
    s = re.sub(r"^[^:]{2,45}:\s+", "", s)
    s = _SRC_DATE_RE_V81.sub("", s)
    s = re.sub(r"\s+\^t\d+\b", "", s)
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), s)
    s = _HEATER_SYN_RE_V81.sub("отопитель", s)
    s = s.lower().replace("ё", "е")
    out: set[str] = set()
    for w in re.findall(r"[а-яa-z0-9]{4,}", s):
        if w.isdigit() or w in _STOP_V81:
            continue
        if any(w.startswith(ps) or ps.startswith(w[:6]) for ps in people_stems if len(ps) >= 4):
            continue
        st = _simple_ru_stem_v81(w)
        if len(st) >= 3 and st not in _STOP_V81:
            out.add(st)
    return out


def _extract_block_meta_v81(blk: list[str]) -> dict:
    head = blk[0] if blk else ""
    full = " ".join(blk)
    plain_full = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), full).lower()
    people = _extract_people_stems_v81(full)
    money: set[int] = set()
    for m_str in _MONEY_RE_V81.findall(plain_full):
        d = re.sub(r"[^\d.,]", "", m_str).replace(",", ".")
        try:
            money.add(round(float(d)))
        except ValueError:
            pass
    hubs = {h for h in ("wildberries", "ozon", "сдэк") if h in plain_full}
    src_m = _SRC_DATE_RE_V81.search(head)
    src_dt = parse_note_date(src_m.group(1), "%d.%m.%Y") if src_m else None
    is_done = bool(re.match(r"^\s*[-*]\s+\[[xX]\]", head))
    cat = _detect_priority_category(head)
    head_stems = _line_content_stems_v81(head, people)
    sub_stems = [_line_content_stems_v81(sub, people) for sub in blk[1:] if sub.strip()]
    return {
        "cat": cat,
        "people": people,
        "money": money,
        "hubs": hubs,
        "src_dt": src_dt,
        "is_done": is_done,
        "sub_count": len(blk) - 1,
        "head_stems": head_stems,
        "sub_stems": sub_stems,
        "char_len": sum(len(x) for x in blk),
    }


def _are_priority_blocks_duplicate_v81(blk_a: list[str], meta_a: dict, blk_b: list[str], meta_b: dict) -> bool:
    from bricks.dedup_core import are_blocks_duplicate
    ok, _ = are_blocks_duplicate(blk_a, blk_b, same_category=(meta_a.get("cat") == meta_b.get("cat")))
    return ok


def _choose_better_priority_block_v81(blk_old: list[str], m_old: dict, blk_new: list[str], m_new: dict) -> tuple[list[str], dict]:
    old_ord = m_old["src_dt"].toordinal() if m_old["src_dt"] is not None else 9_999_999
    new_ord = m_new["src_dt"].toordinal() if m_new["src_dt"] is not None else 9_999_999
    score_old = (m_old["sub_count"], old_ord, m_old["char_len"])
    score_new = (m_new["sub_count"], new_ord, m_new["char_len"])
    win_blk, win_meta = (list(blk_new), dict(m_new)) if score_new >= score_old else (list(blk_old), dict(m_old))
    if (m_old["is_done"] or m_new["is_done"]) and not win_meta["is_done"]:
        win_blk[0] = re.sub(r"^(\s*[-*]\s+)\[[ /]\]", r"\1[x]", win_blk[0], count=1)
        win_meta["is_done"] = True
    return win_blk, win_meta


def _group_priority_lines_by_category(lines: list[str], vindex: FullVaultIndex | None = None) -> list[str]:
    blocks: list[list[str]] = []
    misc_lines: list[str] = []
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        s = ln.strip()
        if not s or PRIORITY_CAT_HEADER_RE.match(s) or re.match(r"^[-*]\s+\[\s\]\s*$", s):
            idx += 1
            continue
        if not ln.startswith(("\t", "  ")) and re.match(r"^[-*]\s+\[[ xX/\-]\]\s*", ln):
            blk = [ln]
            scan = idx + 1
            while scan < len(lines) and lines[scan].startswith(("\t", "  ")):
                if lines[scan].strip():
                    blk.append(lines[scan])
                scan += 1
            blocks.append(blk)
            idx = scan
            continue
        misc_lines.append(ln)
        idx += 1

    kept_blocks: list[tuple[list[str], dict]] = []
    for blk in blocks:
        if not norm_dedup_key(blk[0]):
            continue
        meta = _extract_block_meta_v81(blk)
        matched_i = None
        for ki, (k_blk, k_meta) in enumerate(kept_blocks):
            if _are_priority_blocks_duplicate_v81(k_blk, k_meta, blk, meta):
                matched_i = ki
                break
        if matched_i is not None:
            k_blk, k_meta = kept_blocks[matched_i]
            kept_blocks[matched_i] = _choose_better_priority_block_v81(k_blk, k_meta, blk, meta)
        else:
            kept_blocks.append((blk, meta))

    grouped: dict[str, list[list[str]]] = {}
    for blk, meta in kept_blocks:
        grouped.setdefault(meta["cat"], []).append(blk)

    def _task_sort_key(blk: list[str]) -> tuple[int, int]:
        head = blk[0]
        is_done = 1 if re.match(r"^[-*]\s+\[[xX-]\]", head) else 0
        tm = PRIORITY_TIME_RE.search(head)
        t_min = (int(tm.group(1)) * 60 + int(tm.group(2))) if tm else 9999
        return (is_done, t_min)

    out: list[str] = []
    for cat in sorted(grouped.keys(), key=lambda x: SUMMARY_THEME_ORDER.get(x, 99)):
        raw_lbl = THEME_WIKILINK_LABELS.get(cat, cat)
        disp_lbl = vindex.reconcile_wikilinks(raw_lbl) if vindex is not None else cat
        if out:
            out.append("")
        out.append(f"**{disp_lbl}**:")
        for blk in sorted(grouped[cat], key=_task_sort_key):
            out.extend(blk)
    if misc_lines:
        if out:
            out.append("")
        out.extend(misc_lines)
    return out


def reorganize_priority_tasks_in_note(note_path: Path, vindex: FullVaultIndex | None = None) -> bool:
    if not note_path.exists():
        return False
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    sec = find_outside_fences(raw, PRIORITY_HEADING_RE)
    if not sec:
        return False
    _, h_end, m = sec
    s_end = find_section_end(raw, h_end, len(m.group("hashes")))
    block_lines = raw[h_end:s_end].splitlines()
    hr_idx = next((i for i, l in enumerate(block_lines) if re.match(r"^\s*---+\s*$", l)), None)
    body_lines = block_lines[:hr_idx] if hr_idx is not None else block_lines
    tail_lines = block_lines[hr_idx:] if hr_idx is not None else []
    grouped = _group_priority_lines_by_category(body_lines, vindex=vindex)
    if not grouped:
        return False
    rebuilt = "\n" + "\n".join(grouped) + "\n" + (("\n".join(tail_lines) + "\n") if tail_lines else "\n")
    updated = raw[:h_end] + rebuilt + raw[s_end:].lstrip("\r\n")
    if updated == raw:
        return False
    backup_file(note_path, tag="prio_group")
    atomic_write_text(note_path, updated)
    return True


UNCOMPLETED_SUB_RE = re.compile(r"^(?P<hashes>#{3,6})[ \t]+.*Невыполненные задачи дня.*$", flags=re.IGNORECASE)


def remove_premature_uncompleted(note_path: Path) -> bool:
    if not note_path.exists():
        return False
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    sec = find_outside_fences(raw, UNCOMPLETED_SUB_RE)
    if not sec:
        return False
    h_start, h_end, m = sec
    s_end = find_section_end(raw, h_end, len(m.group("hashes")))
    updated = (raw[:h_start].rstrip() + "\n\n" + raw[s_end:].lstrip("\r\n")).rstrip() + "\n"
    backup_file(note_path, tag="rm_premature_unc")
    atomic_write_text(note_path, updated)
    return True


def close_previous_day_uncompleted(cfg: Config, vindex: FullVaultIndex, prev_day: date) -> bool:
    note_path = cfg.daily_dir / f"{prev_day.strftime(cfg.date_format)}.md"
    if not note_path.exists():
        return False
    raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
    uncompleted = collect_uncompleted_tasks_for_day(cfg, vindex, prev_day, raw)
    unc_body = "\n".join(f"- {u}" for u in uncompleted) if uncompleted else "- все запланированные на день задачи выполнены"
    working = _strip_tomorrow_footer(raw) + "\n"
    usec = find_outside_fences(working, UNCOMPLETED_SUB_RE)
    if usec:
        _, h_end, m = usec
        s_end = find_section_end(working, h_end, len(m.group("hashes")))
        after = working[s_end:].lstrip("\r\n")
        updated = working[:h_end].rstrip() + "\n" + unc_body + (("\n\n" + after) if after else "\n")
    else:
        rsec = find_outside_fences(working, SECTION_HEADING_LINE_RE)
        if rsec:
            _, rh_end, rm = rsec
            rs_end = find_section_end(working, rh_end, len(rm.group("hashes")))
            cur_r = working[rh_end:rs_end].rstrip()
            after = working[rs_end:].lstrip("\r\n")
            updated = working[:rh_end].rstrip() + "\n\n" + cur_r.lstrip("\r\n") + f"\n\n### Невыполненные задачи дня\n{unc_body}" + (("\n\n" + after) if after else "\n")
        else:
            updated = working.rstrip() + f"\n\n## 🎙️ Вечерняя рефлексия\n\n### Невыполненные задачи дня\n{unc_body}\n"
    backup_file(note_path, tag="close_unc")
    atomic_write_text(note_path, _ensure_tomorrow_footer(updated, prev_day, cfg.date_format))
    log.info("Заполнен блок невыполненных задач за прошедший день %s (пунктов: %d).", prev_day.strftime(cfg.date_format), len(uncompleted))
    return True


def _insert_tasks_into_priority_block(text: str, tasks: list[str], source_day_str: str = "", vindex: FullVaultIndex | None = None) -> tuple[str, int]:
    if not tasks:
        return text, 0
    sec = find_outside_fences(text, PRIORITY_HEADING_RE)
    if not sec:
        return text, 0
    _, h_end, m = sec
    s_end = find_section_end(text, h_end, len(m.group("hashes")))
    block_lines = text[h_end:s_end].splitlines()
    hr_idx = next((i for i, l in enumerate(block_lines) if re.match(r"^\s*---+\s*$", l)), None)
    body_lines = block_lines[:hr_idx] if hr_idx is not None else block_lines
    tail_lines = block_lines[hr_idx:] if hr_idx is not None else []

    cleaned_body = [l for l in body_lines if not re.match(r"^\s*[-*]\s+\[\s\]\s*$", l)]
    while cleaned_body and not cleaned_body[0].strip():
        cleaned_body.pop(0)
    while cleaned_body and not cleaned_body[-1].strip():
        cleaned_body.pop()

    incoming_lines: list[str] = []
    for t in tasks:
        if not norm_dedup_key(t):
            continue
        if t.startswith(("\t", "  ")):
            incoming_lines.append(t)
        else:
            incoming_lines.append(f"{t} *(из [[{source_day_str}]])*" if source_day_str else t)
    if not incoming_lines:
        return text, 0

    before_grouped = _group_priority_lines_by_category(cleaned_body, vindex=vindex)
    after_grouped = _group_priority_lines_by_category(cleaned_body + incoming_lines, vindex=vindex)
    if after_grouped == before_grouped:
        return text, 0

    rebuilt = "\n" + "\n".join(after_grouped) + "\n" + (("\n".join(tail_lines) + "\n") if tail_lines else "\n")
    changed_heads = max(1, sum(1 for l in after_grouped if re.match(r"^[-*]\s+\[[ xX/\-]\]", l)) - sum(1 for l in before_grouped if re.match(r"^[-*]\s+\[[ xX/\-]\]", l)))
    return text[:h_end] + rebuilt + text[s_end:].lstrip("\r\n"), changed_heads


def insert_priority_tasks(cfg: Config, note_path: Path, target_day: date, tasks: list[str], source_day_str: str = "", vindex: FullVaultIndex | None = None) -> int:
    if not tasks:
        return 0
    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if not original.strip():
        original = render_daily_template(cfg, target_day)
    updated, added = _insert_tasks_into_priority_block(original, tasks, source_day_str=source_day_str, vindex=vindex)
    if added > 0:
        if note_path.exists():
            backup_file(note_path, tag="priority")
        atomic_write_text(note_path, updated)
    return added


def fill_daily_journal(text: str, journal: dict[str, str]) -> str:
    if not journal:
        return text
    sec = find_outside_fences(text, JOURNAL_HEADING_RE)
    if not sec:
        return text
    _, h_end, m = sec
    s_end = find_section_end(text, h_end, len(m.group("hashes")))
    lines = text[h_end:s_end].splitlines(keepends=True)

    for attr, label in JOURNAL_FIELD_MAP:
        val = (journal.get(attr) or "").strip()
        if not val:
            continue
        field_re = re.compile(rf"^([ \t]*[-*][ \t]+\*\*{re.escape(label)}\*\*:[ \t]*)(.*)$")
        for i, line in enumerate(lines):
            raw_line = line.rstrip("\r\n")
            eol = line[len(raw_line) :] or "\n"
            fm = field_re.match(raw_line)
            if not fm:
                continue
            prefix, cur_val = fm.group(1), fm.group(2).strip()
            if not cur_val:
                lines[i] = f"{prefix}{val}{eol}"
            elif attr != "wellbeing_score" and norm_dedup_key(val) not in norm_dedup_key(cur_val):
                lines[i] = f"{prefix}{cur_val}; {val}{eol}"
            break
    return text[:h_end] + "".join(lines) + text[s_end:]


def collect_uncompleted_tasks_for_day(cfg: Config, vindex: FullVaultIndex, day: date, note_text: str) -> list[str]:
    day_str = day.strftime(cfg.date_format)
    items: list[str] = []
    seen: set[str] = set()

    def add_item(raw: str, suffix: str = "") -> None:
        clean = re.sub(r"^(?:[-*]|\d+\.)\s*(?:\[[ xX-]\]\s*)?", "", raw).strip()
        if not clean:
            return
        dk = norm_dedup_key(clean)
        if not dk or dk in seen:
            return
        seen.add(dk)
        items.append(f"{clean}{suffix}")

    sec = find_outside_fences(note_text, PRIORITY_HEADING_RE)
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(note_text, h_end, len(m.group("hashes")))
        for line in note_text[h_end:s_end].splitlines():
            tm = TASK_RE.match(line)
            if tm and tm.group(1) == " " and tm.group(2).strip():
                add_item(tm.group(2))

    mon = day - timedelta(days=day.weekday())
    week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
    w_path = vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md")
    if w_path.exists():
        in_fence, on_today, base_indent = False, False, 0
        day_anchor_re = re.compile(rf"(?:\[\[(?:[^\]|]*/)?{re.escape(day_str)}(?:\|[^\]]*)?\]\]|^{re.escape(day_str)}\b)")
        for line in w_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            if line.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if day_anchor_re.search(line.lstrip()) and not TASK_RE.match(line):
                on_today = True
                base_indent = len(line) - len(line.lstrip())
                continue
            if on_today:
                if not line.strip() or re.match(r"^#{1,6}\s+", line) or (len(line) - len(line.lstrip())) <= base_indent:
                    on_today = False
                    continue
                tm = TASK_RE.match(line)
                if tm and tm.group(1) == " " and tm.group(2).strip():
                    add_item(tm.group(2), " *(из плана недели)*")

    dei = calc_harada_dei(cfg, day)
    h_path = find_harada_path(cfg, day)
    if dei and h_path:
        done, total, pct = dei
        if done < total:
            items.append(f"[[{h_path.stem}|Квадрат Харады]]: не выполнено {total - done} из {total} (DEI: {pct}%)")

    return items


def render_reflection_blocks(
    data: dict,
    routed_group_keys: set[str] | None = None,
    uncompleted_items: list[str] | None = None,
    control_lines: list[str] | None = None,
    paused_lines: list[str] | None = None,
    vindex: FullVaultIndex | None = None,
) -> str:
    routed = routed_group_keys or set()
    parts: list[str] = []
    t_groups = data.get("themed_paragraphs") or _group_paragraphs_by_theme([("", p) for p in data.get("paragraphs", [])])
    if t_groups:
        parts.append("### Итоги и мысли\n" + _render_themed_summary(t_groups, vindex=vindex))
    if data["goal_alignment"]:
        parts.append("### Вектор к целям\n" + "\n".join(f"- {g}" for g in data["goal_alignment"]))
    if data["insights"]:
        parts.append("### Ключевые инсайты\n" + "\n".join(f"- {i}" for i in data["insights"]))
    if data["task_groups"]:
        g_blocks = []
        for _, title, _, ts in data["task_groups"]:
            if norm_key(title) in routed:
                plain_lines = [_format_routed_checkbox_v76(t, is_routed=True) for t in ts]
                g_blocks.append(f"{title} *(перенесено в план)*:\n" + "\n".join(plain_lines))
            else:
                g_blocks.append(f"{title}:\n" + "\n".join(ts))
        parts.append("### Задачи и планы\n\n" + "\n\n".join(g_blocks))
    if control_lines:
        parts.append("### 🟥 К Контроль\n" + "\n".join(f"- {c}" for c in control_lines))
    if paused_lines:
        parts.append("### ⏸️ Отложенные задачи\n" + "\n".join(f"- {p}" for p in paused_lines))
    if uncompleted_items is not None:
        unc = "\n".join(f"- {u}" for u in uncompleted_items) if uncompleted_items else "- все запланированные на день задачи выполнены"
        parts.append(f"### Невыполненные задачи дня\n{unc}")
    return "\n\n".join(parts).strip()


def _merge_tasks_sub(existing: str, new_groups: list[tuple[str, str, str, list[str]]], routed: set[str]) -> str:
    if not new_groups:
        return existing.strip()
    seen_keys = {norm_dedup_key(l) for l in existing.splitlines() if l.strip().startswith("-")}
    lines = existing.rstrip().splitlines()
    for _, title, _, tasks in new_groups:
        is_routed = norm_key(title) in routed
        fresh = []
        for t in tasks:
            dk = norm_dedup_key(t)
            if not dk or dk in seen_keys:
                continue
            seen_keys.add(dk)
            fresh.append(_format_routed_checkbox_v76(t, is_routed=is_routed))
        if not fresh:
            continue
        disp_title = f"{title} *(перенесено в план)*" if is_routed else title
        tk = norm_key(disp_title.rstrip(":"))
        idx = next((i for i, l in enumerate(lines) if l.strip() and not l.strip().startswith(("-", "*")) and norm_key(l.strip().rstrip(":")) == tk), None)
        if idx is not None:
            pos = idx + 1
            while pos < len(lines) and (lines[pos].lstrip().startswith(("-", "*")) or lines[pos].startswith("  ")):
                pos += 1
            for off, tl in enumerate(fresh):
                lines.insert(pos + off, tl)
        else:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"{disp_title}:")
            lines.extend(fresh)
    return "\n".join(lines).strip()


def _merge_section(
    existing: str,
    data: dict,
    routed: set[str],
    uncompleted_items: list[str],
    control_lines: list[str] | None = None,
    paused_lines: list[str] | None = None,
    vindex: FullVaultIndex | None = None,
) -> str:
    matches = list(re.finditer(r"^###[ \t]+(.+?)[ \t]*$", existing, flags=re.MULTILINE))
    if not matches:
        rendered = render_reflection_blocks(data, routed, uncompleted_items, control_lines, paused_lines)
        return (existing.rstrip() + "\n\n" + rendered).strip() if existing.strip() else rendered

    preamble = existing[: matches[0].start()].strip()
    subs = [(m.group(1).strip(), existing[m.end() : (matches[i + 1].start() if i + 1 < len(matches) else len(existing))].strip()) for i, m in enumerate(matches)]

    def find_sub(needle: str) -> int | None:
        return next((i for i, (t, _) in enumerate(subs) if needle in t.lower()), None)

    t_groups = data.get("themed_paragraphs") or _group_paragraphs_by_theme([("", p) for p in data.get("paragraphs", [])])
    if t_groups:
        i = find_sub("итоги")
        if i is not None:
            subs[i] = (subs[i][0], _merge_themed_summary(subs[i][1], t_groups, vindex=vindex))
        else:
            subs.insert(0, ("Итоги и мысли", _render_themed_summary(t_groups, vindex=vindex)))

    if data["goal_alignment"]:
        i = find_sub("вектор")
        if i is not None:
            norms = {norm_dedup_key(l) for l in subs[i][1].splitlines() if l.strip()}
            fresh = [f"- {g}" for g in data["goal_alignment"] if norm_dedup_key(g) not in norms]
            if fresh:
                subs[i] = (subs[i][0], (subs[i][1] + "\n" + "\n".join(fresh)).strip())
        else:
            pos = (find_sub("итоги") + 1) if find_sub("итоги") is not None else 0
            subs.insert(pos, ("Вектор к целям", "\n".join(f"- {g}" for g in data["goal_alignment"])))

    if data["insights"]:
        i = find_sub("инсайт")
        if i is not None:
            norms = {norm_dedup_key(l) for l in subs[i][1].splitlines() if l.strip()}
            fresh = [f"- {x}" for x in data["insights"] if norm_dedup_key(x) not in norms]
            if fresh:
                subs[i] = (subs[i][0], (subs[i][1] + "\n" + "\n".join(fresh)).strip())
        else:
            anc = find_sub("вектор") if find_sub("вектор") is not None else find_sub("итоги")
            subs.insert((anc + 1) if anc is not None else len(subs), ("Ключевые инсайты", "\n".join(f"- {x}" for x in data["insights"])))

    if data["task_groups"]:
        i = find_sub("задачи и планы")
        if i is not None:
            subs[i] = (subs[i][0], _merge_tasks_sub(subs[i][1], data["task_groups"], routed))
        else:
            rendered_t = _merge_tasks_sub("", data["task_groups"], routed)
            unc_idx = find_sub("невыполненн")
            if unc_idx is not None:
                subs.insert(unc_idx, ("Задачи и планы", rendered_t))
            else:
                subs.append(("Задачи и планы", rendered_t))

    if control_lines is not None:
        c_body = "\n".join(f"- {c}" for c in control_lines) if control_lines else ""
        ci = find_sub("контроль")
        if c_body:
            if ci is not None:
                subs[ci] = ("🟥 К Контроль", c_body)
            else:
                u_pos = find_sub("отложенн") if find_sub("отложенн") is not None else find_sub("невыполненн")
                if u_pos is not None:
                    subs.insert(u_pos, ("🟥 К Контроль", c_body))
                else:
                    subs.append(("🟥 К Контроль", c_body))
    if paused_lines is not None:
        p_body = "\n".join(f"- {p}" for p in paused_lines) if paused_lines else ""
        pi = find_sub("отложенн")
        if p_body:
            if pi is not None:
                subs[pi] = ("⏸️ Отложенные задачи", p_body)
            else:
                u_pos = find_sub("невыполненн")
                if u_pos is not None:
                    subs.insert(u_pos, ("⏸️ Отложенные задачи", p_body))
                else:
                    subs.append(("⏸️ Отложенные задачи", p_body))
    if uncompleted_items is not None:
        unc_body = "\n".join(f"- {u}" for u in uncompleted_items) if uncompleted_items else "- все запланированные на день задачи выполнены"
        unc_i = find_sub("невыполненн")
        if unc_i is not None:
            subs[unc_i] = ("Невыполненные задачи дня", unc_body)
        else:
            notif_i = find_sub("уведомления обработки")
            if notif_i is not None:
                subs.insert(notif_i, ("Невыполненные задачи дня", unc_body))
            else:
                subs.append(("Невыполненные задачи дня", unc_body))

    parts = ([preamble] if preamble else []) + [f"### {t}\n{b}".rstrip() for t, b in subs]
    return "\n\n".join(parts).strip()


def write_daily_reflection(
    cfg: Config,
    vindex: FullVaultIndex,
    note_path: Path,
    day: date,
    data: dict,
    routed_group_keys: set[str] | None = None,
    fill_journal: bool = False,
    control_lines: list[str] | None = None,
    paused_lines: list[str] | None = None,
) -> int:
    routed = set(routed_group_keys or set())
    day_str = day.strftime(cfg.date_format)
    if control_lines:
        seen_c: set[str] = set()
        dedup_c: list[str] = []
        for cl in control_lines:
            cl_clean = sanitize_human_text(cl)
            if not cl_clean or is_unreadable_or_code_line(cl_clean):
                continue
            ck = norm_dedup_key(cl_clean)
            if ck and ck not in seen_c:
                seen_c.add(ck)
                dedup_c.append(cl_clean)
        control_lines = dedup_c[:50]
    if paused_lines:
        seen_p: set[str] = set()
        dedup_p: list[str] = []
        for pl in paused_lines:
            pl_clean = sanitize_human_text(pl)
            if not pl_clean or is_unreadable_or_code_line(pl_clean):
                continue
            pk = norm_dedup_key(pl_clean)
            if pk and pk not in seen_p:
                seen_p.add(pk)
                dedup_p.append(pl_clean)
        paused_lines = dedup_p[:50]
    MAX_SINGLE_WRITE_GROWTH_CHARS = 60000

    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if original.strip():
        backup_file(note_path, tag="daily")
    else:
        original = render_daily_template(cfg, day)

    original_clean = _strip_tomorrow_footer(original) + "\n"
    working = fill_daily_journal(original_clean, data.get("day_journal") or {}) if fill_journal else original_clean

    today_tasks: list[str] = []
    for gkind, title, t_date, tasks in data.get("task_groups", []):
        if gkind == "today_evening" or (gkind == "specific_date" and t_date == day_str):
            today_tasks.extend(tasks)
            routed.add(norm_key(title))
    if today_tasks:
        working, _ = _insert_tasks_into_priority_block(working, today_tasks, vindex=vindex)

    # Блок невыполненных задач заполняется ТОЛЬКО для уже завершившихся прошлых суток (day < date.today())
    uncompleted: list[str] | None = collect_uncompleted_tasks_for_day(cfg, vindex, day, working) if day < date.today() else None
    reflection_data = dict(data)
    reflection_data["task_groups"] = [
        grp for grp in data.get("task_groups", [])
        if not (grp[0] == "today_evening" or (grp[0] == "specific_date" and grp[2] == day_str))
    ]
    rendered = render_reflection_blocks(reflection_data, routed, uncompleted, control_lines, paused_lines, vindex=vindex)

    ph = find_outside_fences(working, PLACEHOLDER_LINE_RE)
    if ph:
        atomic_write_text(note_path, _ensure_tomorrow_footer(working[: ph[0]].rstrip() + "\n\n" + rendered + working[ph[1] :], day, cfg.date_format))
        return len(uncompleted) if uncompleted is not None else 0

    sec = find_outside_fences(working, SECTION_HEADING_LINE_RE)
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(working, h_end, len(m.group("hashes")))
        existing = working[h_end:s_end].strip()
        merged = _merge_section(existing, reflection_data, routed, uncompleted, control_lines, paused_lines, vindex=vindex) if existing else rendered
        after = working[s_end:].lstrip("\r\n")
        final_text = _ensure_tomorrow_footer(working[:h_end].rstrip() + "\n\n" + merged + (("\n\n" + after) if after else "\n"), day, cfg.date_format)
        if len(final_text) - len(original) > MAX_SINGLE_WRITE_GROWTH_CHARS:
            raise RuntimeError(f"Stop-Loss: аномальный рост заметки {note_path.name} (+{len(final_text) - len(original)} симв.) - запись отменена")
        atomic_write_text(note_path, final_text)
        return len(uncompleted) if uncompleted is not None else 0

    fm, body = split_frontmatter(working)
    full_sec = f"## 🎙️ Вечерняя рефлексия\n\n{rendered}\n"
    atomic_write_text(note_path, _ensure_tomorrow_footer((working.rstrip() + "\n\n---\n\n" + full_sec) if body.strip() else (fm.rstrip() + "\n\n" + full_sec), day, cfg.date_format))
    return len(uncompleted) if uncompleted is not None else 0

NOTIFY_HEADING_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Уведомления обработки.*$", flags=re.IGNORECASE)
NOTIFY_SUB_TITLE = "🔔 Уведомления обработки"


def append_obsidian_notification(
    cfg: Config,
    note_path: Path,
    day: date,
    time_str: str,
    header: str,
    details: list[str] | None = None,
    quiet_mode: bool = False,
) -> None:
    # Блок уведомлений обработки в дневник отключен по решению владельца (избежание дублирования разделов)
    log.info("[NOTIFY] %s (%s%s): %s", note_path.name, time_str, ", тихий" if quiet_mode else "", clean_typography(header))
    return
    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if original.strip():
        backup_file(note_path, tag="notify")
    else:
        original = render_daily_template(cfg, day)

    working = _strip_tomorrow_footer(original) + "\n"
    mode_tag = " (тихий режим, в Telegram без звука)" if quiet_mode else ""
    clean_head = clean_typography(header).strip()
    entry_lines = [f"– {time_str}{mode_tag}: {clean_head}"]
    for det in (details or [])[:12]:
        d_clean = CHECKBOX_PREFIX_RE.sub("", clean_typography(det)).lstrip("-•*– ").strip()
        if d_clean:
            entry_lines.append(f"  – {d_clean[:260]}")
    entry_block = "\n".join(entry_lines)
    dedup_sig = norm_dedup_key(f"{time_str} {clean_head}")

    nsec = find_outside_fences(working, NOTIFY_HEADING_RE)
    if nsec:
        _, h_end, m = nsec
        s_end = find_section_end(working, h_end, len(m.group("hashes")))
        cur_body = working[h_end:s_end].strip()
        if dedup_sig and dedup_sig in norm_dedup_key(cur_body):
            return
        new_body = (cur_body + "\n" + entry_block).strip() if cur_body else entry_block
        after = working[s_end:].lstrip("\r\n")
        updated = working[:h_end].rstrip() + "\n" + new_body + (("\n\n" + after) if after else "\n")
        atomic_write_text(note_path, _ensure_tomorrow_footer(updated, day, cfg.date_format))
        return

    rsec = find_outside_fences(working, SECTION_HEADING_LINE_RE)
    if rsec:
        _, rh_end, rm = rsec
        rs_end = find_section_end(working, rh_end, len(rm.group("hashes")))
        cur_r = working[rh_end:rs_end].rstrip()
        after = working[rs_end:].lstrip("\r\n")
        block = f"### {NOTIFY_SUB_TITLE}\n{entry_block}"
        updated = working[:rh_end].rstrip() + "\n\n" + (cur_r.lstrip("\r\n") + "\n\n" + block if cur_r.strip() else block) + (("\n\n" + after) if after else "\n")
        atomic_write_text(note_path, _ensure_tomorrow_footer(updated, day, cfg.date_format))
        return

    updated = working.rstrip() + f"\n\n## 🎙️ Вечерняя рефлексия\n\n### {NOTIFY_SUB_TITLE}\n{entry_block}\n"
    atomic_write_text(note_path, _ensure_tomorrow_footer(updated, day, cfg.date_format))

DEEP_ANSWER_HEADING_RE = re.compile(r"^(?P<hashes>#{2,6})[ \t]+.*Исчерпывающий ответ и аналитика.*$", flags=re.IGNORECASE)
DEEP_ANSWER_TITLE = "## 🧠 Исчерпывающий ответ и аналитика"


def write_deep_answer_section(cfg: Config, note_path: Path, day: date, answer_md: str) -> None:
    if not answer_md or not answer_md.strip():
        return
    original = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
    if original.strip():
        backup_file(note_path, tag="deep_answer")
    else:
        original = render_daily_template(cfg, day)
    working = _strip_tomorrow_footer(original) + "\n"
    sec = find_outside_fences(working, DEEP_ANSWER_HEADING_RE)
    if sec:
        _, h_end, m = sec
        s_end = find_section_end(working, h_end, len(m.group("hashes")))
        cur_body = working[h_end:s_end].strip()
        after = working[s_end:].lstrip("\r\n")
        new_body = (cur_body + "\n\n" + answer_md.strip()).strip() if cur_body else answer_md.strip()
        updated = working[:h_end].rstrip() + "\n\n" + new_body + (("\n\n" + after) if after else "\n")
    else:
        updated = working.rstrip() + f"\n\n{DEEP_ANSWER_TITLE}\n\n{answer_md.strip()}\n"
    atomic_write_text(note_path, _ensure_tomorrow_footer(updated, day, cfg.date_format))

# V79_NO_DUP_ROUTED_BULLET: перенесенные задачи в Задачи и планы без дублирующего [ ] + сохранение отступа \t
def _format_routed_checkbox_v76(raw_line: str, is_routed: bool = True) -> str:
    ln = raw_line or ""
    lead_ws = len(ln) - len(ln.lstrip(" \t"))
    is_sub = ln.startswith("\t") or lead_ws >= 2 or bool(re.match(r"^\s*-\s+-\s*\[", ln))
    m_st = re.match(r"^\s*(?:[-*•–]\s+)*\[([ xX/\-])\]\s*(.*)$", ln)
    if m_st:
        st_ch, body = m_st.group(1), m_st.group(2).strip()
    else:
        st_ch = " "
        body = re.sub(r"^\s*(?:[-*•–]\s+)+", "", ln).strip()
    if is_routed:
        indent = "  " if is_sub else ""
        done_pfx = "✅ " if st_ch.lower() == "x" else ""
        return f"{indent}- {done_pfx}{body}"
    indent = "\t" if is_sub else ""
    return f"{indent}- [{st_ch}] {body}"

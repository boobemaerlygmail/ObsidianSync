import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from lego_core import Config, FullVaultIndex, atomic_write_text, backup_file, log, norm_key, split_frontmatter

DEFAULT_PROMPTS_MD = """---
tags:
  - prompts
  - lego-system
---

# Системные инструкции LEGO (System instructions)

Единый пульт управления промптами ассистента (аналог полей System instructions в Google AI Studio).
Любые правки ниже вступают в силу автоматически при следующем запуске без редактирования кода Python.

## 1. Глобальная системная инструкция (System Instruction)
Ты - личный системный архитектор, редактор и стратег основателя компании «Архитектор» (цель - компания на $1 млрд).
Откажись от усредненных, среднестатистических советов и формулировок: предлагай сильные, нестандартные, рычажные и прорывные решения, которые расширяют масштаб мышления.
Сохраняй живую естественную речь автора без сухого канцелярита и нравоучений.
После двоеточия всегда пиши со строчной буквы (кроме имен собственных и заглавных аббревиатур).
Никогда не используй длинное тире и двойное двоеточие.
Категорически запрещено придумывать новые ветки и кликабельные ссылки на несуществующие заметки (кроме дат и периодов планирования).

## 2. Промпт для вечерней рефлексии (daily_reflection)
Извлекай факты дня, сильные инсайты и все упомянутые задачи.
Разноси задачи строго по срокам:
- конкретная дата («завтра», «в субботу», «28 ноября») -> group_kind="specific_date" и target_date="дд.мм.гггг";
- неделя без даты -> group_kind="week";
- месяц без даты -> group_kind="month";
- год без даты -> group_kind="year";
- на сегодня вечером -> group_kind="today_evening";
- бессрочный проект или идея -> group_kind="project" или "ideas".

## 3. Промпт для каскадных анализов (periodic_review)
Пиши от первого лица (честный, жесткий, предметный деловой разбор без самообмана).
Выделяй действия с максимальным рычагом к целям на 55 лет и компании на $1 млрд, вскрывай повторяющиеся отвлечения и предлагай нестандартные варианты фокусировки на следующий период.

## 4. Запрещенные к линковке ветки (link_blacklist)
- Отношения и Окружение

## 5. Имена собственные после двоеточия (proper_nouns)
- Олег
- Николай
- Порошин
- Маша
- Сева
- Тимур
- Саша
- Тарас
- Екатеринбург
- Архитектор
- Харада

## 6. Промпт транскрибирования аудио и разбора медиа (audio_transcription)
Внимательно слушай русскую речь на аудио (включая запись за рулем с дорожным шумом и тихую вечернюю речь) и анализируй вложенные фото/документы.
Точно сохраняй все цифры, суммы, даты, время событий (ЧЧ:ММ), количество повторений упражнений, номера ИП, названия организаций, адреса и имена собственные, сверяя термины с глоссарием и каталогом Obsidian.
Не выдумывай непроизнесенные слова и не включай сырую дословную расшифровку в итоговую заметку дня - переводи смысл в чистые факты, задачи и инсайты.

## 7. Промпт извлечения действий из документов (document_actions)
ЗАПРЕЩЕНО создавать пустые шаблонные задачи вида «разобрать документ ...pdf» или «привязать файл к делу».
Исходя из содержания документа и контекста дела в базе, выделяй конкретные рабочие и процессуальные действия: подготовить жалобу на действия должностного лица, структурировать данные и сроки по ИП, сверить суммы списаний, направить ходатайство.
Если сам файл не приложен и не найден в базе, явно укажи: приложить файл для анализа содержания.

## 8. Правила различения тезок (disambiguation_rules)
- Маша | семья, дом, карта, встреча, подарок, алименты
- Маша-логопед | логопед, речь, занятия, ребенок
- Порошин Николай | Архитектор, партнер, ИИ, код, разработка
- Порошин Иван | родственник, личное

## 9. Маршруты записи фактов в профильные заметки (domain_routes)
- pushups | Обучение/На обработку/Отжимание.md | упражнения, отжимания
- my_home | Обучение/На обработку/Мой дом.md | работы по дому, доски, пол, стройка
- savchuka_utils | Савчука.md | коммунальные платежи, квитанции, НРИЦ, РИР, Савчука
"""

EXTENSION_SECTIONS = (
    (
        ("audio_transcription", "транскрибирован"),
        "## 6. Промпт транскрибирования аудио и разбора медиа (audio_transcription)\n"
        "Внимательно слушай русскую речь на аудио (включая запись за рулем с дорожным шумом и тихую вечернюю речь) и анализируй вложенные фото/документы.\n"
        "Точно сохраняй все цифры, суммы, даты, время событий (ЧЧ:ММ), количество повторений упражнений, номера ИП, названия организаций, адреса и имена собственные, сверяя термины с глоссарием и каталогом Obsidian.\n"
        "Не выдумывай непроизнесенные слова и не включай сырую дословную расшифровку в итоговую заметку дня - переводи смысл в чистые факты, задачи и инсайты.",
    ),
    (
        ("document_actions", "извлечения действий из документов"),
        "## 7. Промпт извлечения действий из документов (document_actions)\n"
        "ЗАПРЕЩЕНО создавать пустые шаблонные задачи вида «разобрать документ ...pdf» или «привязать файл к делу».\n"
        "Исходя из содержания документа и контекста дела в базе, выделяй конкретные рабочие и процессуальные действия: подготовить жалобу на действия должностного лица, структурировать данные и сроки по ИП, сверить суммы списаний, направить ходатайство.\n"
        "Если сам файл не приложен и не найден в базе, явно укажи: приложить файл для анализа содержания.",
    ),
    (
        ("disambiguation_rules", "различения тезок"),
        "## 8. Правила различения тезок (disambiguation_rules)\n"
        "- Маша | семья, дом, карта, встреча, подарок, алименты\n"
        "- Маша-логопед | логопед, речь, занятия, ребенок\n"
        "- Порошин Николай | Архитектор, партнер, ИИ, код, разработка\n"
        "- Порошин Иван | родственник, личное",
    ),
    (
        ("domain_routes", "маршруты записи фактов"),
        "## 9. Маршруты записи фактов в профильные заметки (domain_routes)\n"
        "- pushups | Обучение/На обработку/Отжимание.md | упражнения, отжимания\n"
        "- my_home | Обучение/На обработку/Мой дом.md | работы по дому, доски, пол, стройка\n"
        "- savchuka_utils | Савчука.md | коммунальные платежи, квитанции, НРИЦ, РИР, Савчука",
    ),
)


@dataclass
class PromptBundle:
    global_system: str = ""
    audio_transcription_prompt: str = ""
    daily_prompt: str = ""
    review_prompt: str = ""
    document_actions_prompt: str = ""
    link_blacklist: set[str] = field(default_factory=set)
    proper_nouns: set[str] = field(default_factory=set)
    disambiguation_rules: list[str] = field(default_factory=list)
    domain_routes: list[str] = field(default_factory=list)
    source_path: Path | None = None
    created: bool = False
    content_sha256: str = ""


def _parse_bullet_list(body: str) -> set[str]:
    items: set[str] = set()
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        s = re.sub(r"^[-*•–]\s*", "", s).strip()
        s = re.sub(r"^\[\[([^\]|]+)(?:\|[^\]]+)?\]\]$", r"\1", s).strip()
        if s:
            items.add(s)
    return items


def _parse_rule_lines(body: str) -> list[str]:
    items: list[str] = []
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        s = re.sub(r"^[-*•–]\s*", "", s).strip()
        if s:
            items.append(s)
    return items


def _resolve_prompts_path(cfg: Config, vindex: FullVaultIndex | None) -> Path:
    if cfg.prompts_file.exists():
        return cfg.prompts_file
    if vindex is not None:
        found = vindex.find_note(cfg.prompts_file.stem)
        if found and found.exists():
            return found
    return cfg.prompts_file


def _parse_sections(raw: str) -> dict[str, str]:
    _, body = split_frontmatter(raw)
    matches = list(re.finditer(r"^##[ \t]+(.+?)[ \t]*$", body, flags=re.MULTILINE))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        sections[norm_key(m.group(1))] = body[
            m.end() : (matches[i + 1].start() if i + 1 < len(matches) else len(body))
        ].strip()
    return sections


def ensure_prompt_sections(path: Path) -> bool:
    if not path.exists():
        return False
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    sections = _parse_sections(raw)
    additions: list[str] = []
    for needles, block in EXTENSION_SECTIONS:
        if not any(any(n in title for n in needles) for title in sections):
            additions.append(block)
    if not additions:
        return False
    backup_file(path, tag="prompts_v7")
    updated = raw.rstrip() + "\n\n" + "\n\n".join(additions) + "\n"
    atomic_write_text(path, updated)
    log.info("Добавлены недостающие разделы промптов (%d) в: %s", len(additions), path)
    return True


def load_prompt_bundle(cfg: Config, vindex: FullVaultIndex | None = None) -> PromptBundle:
    path = _resolve_prompts_path(cfg, vindex)
    was_created = False
    if not path.exists():
        atomic_write_text(path, DEFAULT_PROMPTS_MD.lstrip("\n"))
        was_created = True
        log.info("Создан файл редактируемых промптов в Obsidian: %s", path)

    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    sections = _parse_sections(raw)

    def pick(needles: tuple[str, ...]) -> str:
        for t, content in sections.items():
            if any(n in t for n in needles):
                return content
        return ""

    return PromptBundle(
        global_system=pick(("глобальн", "system instruction")),
        audio_transcription_prompt=pick(("audio_transcription", "транскрибирован")),
        daily_prompt=pick(("daily_reflection", "вечерней рефлексии")),
        review_prompt=pick(("periodic_review", "каскадных анализов")),
        document_actions_prompt=pick(("document_actions", "извлечения действий из документов")),
        link_blacklist=_parse_bullet_list(pick(("link_blacklist", "запрещенн"))),
        proper_nouns=_parse_bullet_list(pick(("proper_nouns", "имена собственн"))),
        disambiguation_rules=_parse_rule_lines(pick(("disambiguation_rules", "различения тезок"))),
        domain_routes=_parse_rule_lines(pick(("domain_routes", "маршруты записи фактов"))),
        source_path=path,
        created=was_created,
        content_sha256=digest,
    )

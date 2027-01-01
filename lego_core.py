import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = BASE_DIR / "sync_reflection.py"
ENV_PATH = BASE_DIR / ".env"
STATE_FILE = BASE_DIR / "state.json"
PENDING_MEDIA_DIR = BASE_DIR / "pending_media"
LEGACY_AUDIO_DIR = BASE_DIR / "pending_audio"
BACKUP_DIR = BASE_DIR / "backups"
LOCK_FILE = BASE_DIR / "sync.lock"
REMINDERS_LOCK_FILE = BASE_DIR / "reminders.lock"
SCHEDULE_FILE = BASE_DIR / "schedule.json"
LOG_FILE = BASE_DIR / "sync.log"

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
ERROR_ALERT_COOLDOWN_SEC = 3600
FENCE = chr(96) * 3

MONTHS_RU = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}
DAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
GROUP_ORDER = {
    "today_evening": 0, "specific_date": 1, "week": 2,
    "month": 3, "year": 4, "project": 5, "ideas": 6,
}
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}

SKIP_DIR_NAMES = {".obsidian", ".trash", ".git", ".agents", ".claude", ".opencode", "copilot", "шаблоны", "templates", "пароли", "passwords", "secrets"}
PASSWORD_TAGS = {"пароль", "пароли", "password", "passwords", "secret", "secrets", "credentials"}
PASSWORD_FILE_RE = re.compile(
    r"парол|password|passwd|аккаунт|telegram|секрет|secret|2fa|seed[- ]?фраз|ключи доступа|логин",
    flags=re.IGNORECASE,
)
MELD_ENCRYPT_RE = re.compile(r"(?:%%)?🔐.*?🔐(?:%%)?", flags=re.DOTALL)
AGE_ENCRYPT_RE = re.compile(r"-----BEGIN AGE ENCRYPTED FILE-----.*?-----END AGE ENCRYPTED FILE-----", flags=re.DOTALL)
SECRET_LINE_RE = re.compile(
    r"(?im)^.*(?:парол[ьяеи]|password|passwd|логин|login|cvv|пин[- ]?код|api[_-]?key|secret[_-]?key|seed[- ]?фраз).*$"
)
CARD_NUMBER_RE = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")
API_TOKEN_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,})\b")

FENCED_CODE_RE = re.compile(FENCE + r".*?" + FENCE, flags=re.DOTALL)
WIKILINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|([^\]]+?))?\]\]")
BARE_DATE_RE = re.compile(r"(?<!\d)(\d{2}\.\d{2}\.\d{4})(?!\d)")
CALENDAR_LINK_RE = re.compile(
    r"^(?:\d{2}\.\d{2}\.\d{4}|(?:Анализ |анализ )?недел[ия] с \d{2}\.\d{2}\.\d{4} по \d{2}\.\d{2}\.\d{4}|"
    r"(?:План на|Анализ|анализ месяца) [а-яА-ЯёЁ]+ \d{4}(?: года)?|План на \d{4} год|(?:Анализ|анализ) \d{4} года|Цели на \d+ лет)$",
    flags=re.IGNORECASE,
)

RU_ENDINGS = (
    "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими",
    "ией", "ою", "ею", "ой", "ей", "ом", "ем", "ах", "ях", "ов", "ев",
    "ий", "ый", "ая", "яя", "ое", "ее", "ые", "ие", "ую", "юю",
    "им", "ым", "ам", "ям", "их", "ых", "ии", "ия", "ию",
    "а", "я", "у", "ю", "ы", "и", "е", "о", "ь", "й",
)
MOY_FORMS = {"мой", "моя", "мое", "мои", "моего", "моей", "моем", "моему", "моим", "моих", "моими", "мою"}
FLEETING_VOWEL_RE = re.compile(r"[ое]([бвгджзклмнпрстфхцчшщ])$")

DEFAULT_PROPER_NOUNS = {
    "олег", "олега", "олегу", "олегом", "николай", "николая", "николаю", "николаем",
    "порошин", "порошина", "порошину", "порошиным", "маша", "маши", "маше", "машу",
    "сева", "севы", "севе", "севкин", "севкина", "тимур", "тимура", "тимуру",
    "саша", "саше", "саши", "таланкин", "таланкину", "тарас", "тараса", "тарасу",
    "катерина", "татьяна", "могиленских", "мартынюк", "вознюк", "ивлев", "харьков",
    "екатеринбург", "москва", "россия", "архитектор", "архитектора", "харада", "харады",
    "ганта", "обсидиан", "телеграм", "гугл",
}
COLON_CAP_WORD_RE = re.compile(r"(:[ \t]+)([А-ЯЁ])([а-яё]+)\b")
COLON_CAP_SINGLE_RE = re.compile(r"(:[ \t]+)([ВСКОУЯАИ])(?=[ \t]+[а-яёА-ЯЁa-zA-Z0-9\[])")


def sanitize_secret(text: str, secret: str = "") -> str:
    cleaned = text.replace(secret, "***") if secret else text
    cleaned = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot***", cleaned)
    cleaned = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer ***", cleaned, flags=re.IGNORECASE)
    return re.sub(r"AIza[0-9A-Za-z_-]{20,}", "AIza***", cleaned)


def setup_logging() -> logging.Logger:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", handlers=handlers, force=True)
    return logging.getLogger("obsidian_lego")


log = setup_logging()


def _excepthook(exc_type, exc_value, exc_tb) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    log.critical("Неперехваченное исключение:\n%s", sanitize_secret("".join(traceback.format_exception(exc_type, exc_value, exc_tb))))


sys.excepthook = _excepthook

try:
    import yaml
    from dotenv import load_dotenv
    from pydantic import BaseModel, Field
except ImportError as exc:
    log.critical("Отсутствует пакет Python (%s). Установите зависимости.", exc)
    sys.exit(1)


class TaskItem(BaseModel):
    sphere: str = Field(description="Точная вики-ссылка существующей сферы/проекта из каталога или пустая строка (запрещено выдумывать новые ветки)")
    text: str = Field(description="Конкретный шаг со строчной буквы, без '- [ ]', без длинного тире и без двойных двоеточий")
    priority: Literal["high", "medium", "low"] = Field(description="high (рычаг/срочно), medium (важно), low (перспектива)")
    due_time: str = Field(default="", description="Если указано конкретное время события, строго ЧЧ:ММ (например '16:00'); иначе пустая строка")
    substeps: list[str] = Field(default_factory=list, description="Если задача включает 2+ последовательных действия, обязательно разбей их на атомарные шаги (по 1 действию на шаг)")


class TaskGroup(BaseModel):
    group_kind: Literal["today_evening", "specific_date", "week", "month", "year", "project", "ideas"]
    target_date: str = Field(default="", description="Для specific_date строго дд.мм.гггг (например '28.11.2026'); иначе пустая строка")
    group_title: str = Field(description="Заголовок группы без двоеточия в конце")
    tasks: list[TaskItem]


class DayJournal(BaseModel):
    win_of_day: str = Field(default="", description="Победа дня со строчной буквы (пусто, если не упоминалась)")
    architect_progress: str = Field(default="", description="Что сделано в «Архитектор» со строчной буквы (пусто, если не упоминалось)")
    wellbeing_score: str = Field(default="", description="Самочувствие 1-10 (СТРОГО если автор явно назвал самочувствие, иначе пусто)")
    deviations_and_gratitude: str = Field(default="", description="Отклонения и за что благодарить со строчной буквы (пусто, если не упоминалось)")
    prep_for_tomorrow: str = Field(default="", description="Подготовка и главный фокус на завтра со строчной буквы (пусто, если не упоминалось)")


class CompletedItemMatch(BaseModel):
    item_id: str = Field(description="Точный ID из списка открытых пунктов (D1, W2, H5)")
    evidence: str = Field(default="", description="Короткий факт из сообщения, подтверждающий выполнение")
    confidence: Literal["high", "medium"] = Field(default="high", description="high - прямое подтверждение выполнения, medium - косвенное")


class DomainEntry(BaseModel):
    route_id: str = Field(description="Точный route_id из списка маршрутов профильных заметок")
    details: str = Field(description="Строго ТОЛЬКО узкий атомарный факт для этой вкладки в ее действующем формате (без чужих тем абзаца, без даты, без префикса имени вкладки и БЕЗ Кайдзен/SDCA-выводов)")  # SCHEMA_PURITY_V2
    entry_date: str = Field(default="", description="Если дата события или фото спидометра отличается от даты дневника, укажи строго дд.мм.гггг; иначе пусто")


class JournalThemeItem(BaseModel):
    theme: str = Field(description="Тема или сфера из каталога, например [[Архитектор]], [[Мой дом]]")
    importance_rank: int = Field(description="Ранг важности для целей (1 - максимальный рычаг, далее по убыванию)")
    summary: str = Field(description="Конкретный результат или задача по теме со строчной буквы без дублирования других полей")


class EveningJournalOutput(BaseModel):
    win_of_day: str = Field(default="", description="1 главная победа дня одной лаконичной фразой без повторения списка задач")
    themed_results: list[JournalThemeItem] = Field(default_factory=list, description="Результаты дня по темам в порядке убывания важности для целей, без дублей")
    architect_progress: list[str] = Field(default_factory=list, description="Уникальные шаги именно по «Архитектору» по убыванию важности без повторения win_of_day")
    wellbeing_score: str = Field(default="", description="Самочувствие (1-10) и краткое состояние строго по фактам дня")
    deviations_and_gratitude: str = Field(default="", description="Главные отклонения и за что их можно благодарить")
    prep_for_tomorrow: list[str] = Field(default_factory=list, description="Топ-3 шага подготовки на завтра по убыванию важности")


class TaskLifecycleAction(BaseModel):
    action: Literal["progress", "put_on_control", "remove_from_control", "pause", "resume", "set_condition"] = Field(
        description="progress - зафиксировать ход/причину (перевести в [/]); put_on_control - поставить на контроль (🟥 К); remove_from_control - снять с контроля; pause - отложить; resume - вернуть с паузы в работу; set_condition - обновить условие возобновления"
    )
    item_id: str = Field(default="", description="ID существующей задачи (D1, W1, C1, P1), если применимо; иначе пусто")
    title: str = Field(default="", description="Краткое название задачи, если создается новая контрольная или отложенная задача")
    sphere: str = Field(default="", description="Сфера/проект ссылкой из каталога")
    note: str = Field(default="", description="Ход выполнения или причина невыполнения/переноса")
    is_blocker: bool = Field(default=False, description="True если note описывает причину невыполнения/задержки; False если прогресс")
    condition: str = Field(default="", description="Условие возобновления отложенной задачи или ожидаемый результат на контроле")
    target_date: str = Field(default="", description="Целевая дата дд.мм.гггг при переводе с паузы в работу или снятии с контроля")
    due_time: str = Field(default="", description="Время ЧЧ:ММ при возврате задачи в работу")
    explicit_operator_command: bool = Field(default=False, description="STRICT_CONTROL_SCHEMA_V1: True ТОЛЬКО если оператор прямо и явно дал команду снять задачу с контроля ('сними с контроля', 'убери с контроля', 'можно снимать с контроля'); иначе строго False")
    operator_command_quote: str = Field(default="", description="Точная короткая цитата прямой команды оператора на снятие с контроля; пусто если прямой команды не было")


class ThemedSummaryBlock(BaseModel):
    theme: str = Field(description="Строго одна тема из списка: Архитектор, ПЗГО, Право, Машина, Мой дом, Финансы, Тело и режим, Окружение и семья, Прочее")
    paragraphs: list[str] = Field(default_factory=list, description="Абзацы строго по этой теме без дублирования")


class ReflectionOutput(BaseModel):
    summary_paragraphs: list[str] = Field(default_factory=list, description="Резервный плоский список абзацев (предпочтительно заполнять themed_summary)")
    themed_summary: list[ThemedSummaryBlock] = Field(default_factory=list, description="Группировка всех итогов и мыслей дня по темам (Архитектор, ПЗГО, Право, Машина, Мой дом, Финансы, Тело и режим, Окружение и семья, Прочее)")
    day_journal: DayJournal = Field(default_factory=DayJournal, description="Поля шаблона 'Журнал результатов дня' строго по фактам сообщений")
    goal_alignment: list[str] = Field(description="Строго через призму Кайдзен (PDCA): 1) сдвиг +1% к целям (измеримый факт Гэмба); 2) потери Муда/Мура/Мури и корневая причина (5 Почему); 3) защита от ошибки (Пока-ёкэ) или микрошаг на завтра. СТРОГО сверяй места, направления, имена и цифры с themed_summary без подмены фактов")
    insights: list[str] = Field(description="Ключевые выводы и Кайдзен-стандарты (SDCA) дня без маркеров: какие удачные практики закрепляем в стандарт")
    task_groups: list[TaskGroup] = Field(description="Задачи по срокам: specific_date, week, month, year, today_evening, project, ideas")
    completed_items: list[CompletedItemMatch] = Field(default_factory=list, description="Пункты из открытых задач (D/W) и Квадрата Харады (H), о выполнении которых сообщил автор")
    domain_entries: list[DomainEntry] = Field(default_factory=list, description="Факты для записи в профильные заметки по route_id")
    lifecycle_updates: list[TaskLifecycleAction] = Field(default_factory=list, description="Изменения хода выполнения ([/]), постановка/снятие с контроля (🟥 К) и пауза/возобновление отложенных задач (⏸️)")
    lookup_query: str = Field(default="", description="Если автор запрашивает данные из базы знаний (адрес, телефон, контакты, досье персонажа), укажи точную суть запроса; иначе пусто")
    is_pure_query: bool = Field(default=False, description="True ТОЛЬКО если сообщение является исключительно запросом справки и не требует записи в дневник")
    needs_deep_answer: bool = Field(default=False, description="True если во входящих (фото вопросов + голосовые разъяснения, PDF или текст) требуется подготовить развёрнутый исчерпывающий ответ, статистику или аналитику по базе Obsidian и внешним данным")
    deep_answer_topic: str = Field(default="", description="Если needs_deep_answer=True, укажи точный фокус запроса и ключевые слова для поиска по Obsidian и в интернете; иначе пусто")


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_chat_id: int | None
    allowed_user_id: int | None
    ingest_mode: str
    cf_buffer_url: str
    cf_api_key: str
    cf_reminder_url: str
    cf_reminder_key: str
    gemini_api_key: str
    gemini_model: str
    gemini_fallback_model: str
    thinking_level: str
    stt_prepass_model: str
    vault_root: Path
    daily_dir: Path
    goals_dir: Path
    harada_dir: Path
    daily_template_path: Path
    prompts_file: Path
    glossary_file: Path
    date_format: str
    day_cutoff_hour: int
    enable_plan_router: bool
    route_week_to_month_plan: bool
    route_to_week_note: bool
    use_forward_origin_date: bool
    allow_entity_wikilinks: bool
    enable_auto_entity_links: bool
    enable_auto_complete: bool
    enable_domain_router: bool
    enable_reminders: bool
    day_journal_evening_hour: int


class SingleInstanceLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fp = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                # Windows допускает mandatory-блокировку байта 0 без предварительного read/write
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fp.close()
            self._fp = None
            raise RuntimeError(f"Блокировка {self.lock_path.name} уже занята другим процессом.")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._fp:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fp.seek(0)
                    msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                self._fp.close()
                self._fp = None


def _env_bool(key: str, default: bool) -> bool:
    raw = (os.getenv(key) or "").strip().lower()
    return default if not raw else (raw not in ("0", "false", "no", "off"))


def load_config() -> Config:
    if not ENV_PATH.exists():
        log.error("Файл .env не найден: %s", ENV_PATH)
        sys.exit(1)
    load_dotenv(ENV_PATH, encoding="utf-8-sig")

    def req(key: str) -> str:
        val = (os.getenv(key) or "").strip()
        if not val or "ВСТАВЬТЕ_СЮДА" in val:
            log.error("Заполните параметр %s в файле %s", key, ENV_PATH)
            sys.exit(1)
        return val

    vault_root = Path(req("VAULT_ROOT"))
    if not vault_root.exists():
        log.error("Папка Obsidian Vault не найдена: %s", vault_root)
        sys.exit(1)

    daily_subdir = (os.getenv("DAILY_SUBDIR") or "Дневник").strip()
    goals_subdir = (os.getenv("GOALS_SUBDIR") or "Обучение/Цели").strip()
    harada_subdir = (os.getenv("HARADA_SUBDIR") or "Харада").strip()
    tpl_rel = (os.getenv("DAILY_TEMPLATE_PATH") or "Шаблоны/harada-obsidian-tracker.md").strip()
    prompts_rel = (os.getenv("PROMPTS_FILE") or "Промпты/Системные инструкции LEGO.md").strip()
    allowed_raw = (os.getenv("TG_ALLOWED_CHAT_ID") or "").strip()
    allowed_user_raw = (os.getenv("TG_ALLOWED_USER_ID") or "").strip()
    ingest_mode = (os.getenv("INGEST_MODE") or "telegram").strip().lower()
    if ingest_mode not in ("telegram", "cloudflare"):
        ingest_mode = "telegram"
    t_level = (os.getenv("GEMINI_THINKING_LEVEL") or "low").strip().lower()
    if t_level not in ("low", "medium", "high", "xhigh"):
        t_level = "low"

    return Config(
        bot_token=req("TG_BOT_TOKEN"),
        allowed_chat_id=int(allowed_raw) if allowed_raw.lstrip("-").isdigit() else None,
        allowed_user_id=int(allowed_user_raw) if allowed_user_raw.lstrip("-").isdigit() else None,
        ingest_mode=ingest_mode,
        cf_buffer_url=(os.getenv("CF_BUFFER_URL") or "").strip().rstrip("/"),
        cf_api_key=(os.getenv("CF_API_KEY") or "").strip(),
        cf_reminder_url=(os.getenv("CF_REMINDER_URL") or "").strip().rstrip("/"),
        cf_reminder_key=(os.getenv("CF_REMINDER_KEY") or "").strip(),
        gemini_api_key=req("GEMINI_API_KEY"),
        gemini_model=(os.getenv("GEMINI_MODEL") or "gemini-4-hydrogen").strip(),
        gemini_fallback_model=(os.getenv("GEMINI_FALLBACK_MODEL") or "gemini-3.8-flash").strip(),
        thinking_level=t_level,
        stt_prepass_model=(os.getenv("STT_PREPASS_MODEL") or "").strip(),
        vault_root=vault_root,
        daily_dir=(vault_root / daily_subdir) if daily_subdir else vault_root,
        goals_dir=vault_root / goals_subdir,
        harada_dir=vault_root / harada_subdir,
        daily_template_path=vault_root / tpl_rel,
        prompts_file=vault_root / prompts_rel,
        glossary_file=vault_root / (os.getenv("GLOSSARY_FILE") or "Glossary.md").strip(),
        date_format=(os.getenv("DATE_FORMAT") or "%d.%m.%Y").strip(),
        day_cutoff_hour=int(os.getenv("DAY_CUTOFF_HOUR") or "5"),
        enable_plan_router=_env_bool("ENABLE_PLAN_ROUTER", True),
        route_week_to_month_plan=_env_bool("ROUTE_WEEK_TO_MONTH_PLAN", False),
        route_to_week_note=_env_bool("ROUTE_TO_WEEK_NOTE", True),
        use_forward_origin_date=_env_bool("USE_FORWARD_ORIGIN_DATE", True),
        allow_entity_wikilinks=_env_bool("ALLOW_ENTITY_WIKILINKS", True),
        enable_auto_entity_links=_env_bool("ENABLE_AUTO_ENTITY_LINKS", True),
        enable_auto_complete=_env_bool("ENABLE_AUTO_COMPLETE", True),
        enable_domain_router=_env_bool("ENABLE_DOMAIN_ROUTER", True),
        enable_reminders=_env_bool("ENABLE_REMINDERS", True),
        day_journal_evening_hour=int(os.getenv("DAY_JOURNAL_EVENING_HOUR") or "21"),
    )


def find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        wg = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / f"{name}.exe"
        if wg.exists():
            return str(wg)
    return None


def _atomic_write_text_raw(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(content, encoding="utf-8")
    try:
        for attempt in range(1, 5):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.5 * attempt)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, content: str) -> None:
    p_obj = Path(path)
    out_text = content
    if isinstance(content, str) and p_obj.suffix.lower() == ".md":
        low_parts = [pt.lower() for pt in p_obj.parts]
        excluded_dirs = {".obsidian", ".trash", ".git", "шаблоны", "templates", "промпты", "пароли", "passwords"}
        is_vault_md = ("obsidian vault" in low_parts) and (p_obj.name.lower() != "системные инструкции lego.md")
        try:
            from bricks.ru_orthography import (
                EXCLUDED_VAULT_DIRS,
                convert_verbal_dates_to_clickable,
                enforce_russian_orthography_md,
                should_apply_full_orthography,
            )
            excluded_dirs = set(EXCLUDED_VAULT_DIRS)
            if "obsidian vault" in low_parts and not any(ex in low_parts for ex in excluded_dirs):
                if should_apply_full_orthography(p_obj):
                    out_text = _ensure_clickable_dates_core(enforce_russian_orthography_md(out_text))
                elif p_obj.name.lower() != "системные инструкции lego.md":
                    out_text = _ensure_clickable_dates_core(convert_verbal_dates_to_clickable(out_text))
        except Exception:
            pass
        # UNIQUE_H2_WRITE_GUARD_V85: глобальный барьер против дублирования секций ## при любой записи в Vault
        if is_vault_md and not any(ex in low_parts for ex in excluded_dirs) and "## " in out_text:
            try:
                from bricks.dedup_core import deduplicate_markdown_h2_sections
                out_text, _ = deduplicate_markdown_h2_sections(out_text)
            except Exception:
                pass
    _atomic_write_text_raw(p_obj, out_text)


# WIN_SAFE_BACKUP_V1: защита от WinError 123 / MAX_PATH (безопасное имя, хэш пути, поддержка длинных путей Windows)
def _win_safe_fs_path(p: Path) -> str:
    try:
        s = str(p.resolve())
    except OSError:
        s = str(p)
    if os.name == "nt" and len(s) >= 240 and not s.startswith("\\\\?\\"):
        if s.startswith("\\\\"):
            return "\\\\?\\UNC\\" + s[2:]
        return "\\\\?\\" + s
    return s


def backup_file(path: Path, tag: str = 'bak'):
    import hashlib
    src = Path(path)
    if not src.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    raw_stem = src.stem or 'file'
    clean_stem = re.sub(r'[<>:"/\\?*|\x00-\x1f]+', '_', raw_stem).strip(' .')
    if not clean_stem:
        clean_stem = 'file'
    if clean_stem.upper() in ('CON', 'PRN', 'AUX', 'NUL', 'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9', 'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9'):
        clean_stem = '_' + clean_stem
    path_hash = hashlib.sha1(str(src).encode('utf-8', errors='ignore')).hexdigest()[:8]
    if len(clean_stem) > 55 or clean_stem != raw_stem:
        clean_stem = f'{clean_stem[:55].rstrip(" ._")}_{path_hash}'
    clean_tag = re.sub(r'[^A-Za-z0-9_\-]+', '_', str(tag or 'bak')).strip('_')[:32] or 'bak'
    clean_ext = re.sub(r'[^A-Za-z0-9.]+', '', src.suffix or '.md')[:12] or '.md'
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    dst = BACKUP_DIR / f'{clean_stem}_{clean_tag}_{ts}{clean_ext}'
    src_s = _win_safe_fs_path(src)
    dst_s = _win_safe_fs_path(dst)
    try:
        shutil.copy2(src_s, dst_s)
    except OSError:
        shutil.copyfile(src_s, dst_s)
    return dst

def save_chat_id_to_env(chat_id: int) -> None:
    text = ENV_PATH.read_text(encoding="utf-8-sig")
    pat = r"^\s*TG_ALLOWED_CHAT_ID\s*=.*$"
    new_text = re.sub(pat, f"TG_ALLOWED_CHAT_ID={chat_id}", text, flags=re.MULTILINE) if re.search(pat, text, flags=re.MULTILINE) else (text.rstrip() + f"\nTG_ALLOWED_CHAT_ID={chat_id}\n")
    atomic_write_text(ENV_PATH, new_text)


def load_state() -> dict:
    empty = {"last_update_id": 0, "seen_update_ids": [], "pending": [], "commands": [], "error_alerts": {}, "security_blocked": 0, "sent_reminders": {}, "finalized_days": [], "finalized_day_digests": {}, "deferred_tg_notifications": [], "sunday_reports_sent": [], "daily_sync_digests": {}, "daily_fin_digests": {}, "closed_uncompleted_days": [], "monthly_reports_sent": [], "yearly_reports_sent": [], "last_schedule_hash": "", "last_schedule_push_ts": 0.0}
    if not STATE_FILE.exists():
        return empty
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        return {
            "last_update_id": int(data.get("last_update_id", 0)),
            "seen_update_ids": list(data.get("seen_update_ids", [])),
            "pending": list(data.get("pending", [])),
            "commands": list(data.get("commands", [])),
            "error_alerts": dict(data.get("error_alerts", {})),
            "security_blocked": int(data.get("security_blocked", 0)),
            "sent_reminders": dict(data.get("sent_reminders", {})),
            "finalized_days": list(data.get("finalized_days", [])),
            "finalized_day_digests": dict(data.get("finalized_day_digests") or {}),
            "deferred_tg_notifications": list(data.get("deferred_tg_notifications") or []),
            "sunday_reports_sent": list(data.get("sunday_reports_sent") or []),
            "daily_sync_digests": dict(data.get("daily_sync_digests") or {}),
            "daily_fin_digests": dict(data.get("daily_fin_digests") or {}),
            "closed_uncompleted_days": list(data.get("closed_uncompleted_days") or []),
            "monthly_reports_sent": list(data.get("monthly_reports_sent") or []),
            "yearly_reports_sent": list(data.get("yearly_reports_sent") or []),
            "last_schedule_hash": str(data.get("last_schedule_hash") or ""),
            "last_schedule_push_ts": float(data.get("last_schedule_push_ts") or 0.0),
        }
    except (OSError, json.JSONDecodeError, ValueError):
        log.warning("state.json поврежден - создаю чистое состояние.")
        return empty


def save_state(state: dict) -> None:
    state["seen_update_ids"] = sorted(set(state["seen_update_ids"]))[-1000:]
    atomic_write_text(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def is_quiet_hours(dt: datetime | None = None) -> bool:
    cur = dt if dt is not None else datetime.now().astimezone()
    return cur.hour >= 22 or cur.hour < 5 or (cur.hour == 5 and cur.minute < 50)


def redact_passwords_only(text: str) -> str:
    text = MELD_ENCRYPT_RE.sub("[ЗАШИФРОВАННЫЙ БЛОК]", text)
    text = AGE_ENCRYPT_RE.sub("[ЗАШИФРОВАННЫЙ БЛОК AGE]", text)
    text = SECRET_LINE_RE.sub("[ПАРОЛЬ СКРЫТ]", text)
    text = CARD_NUMBER_RE.sub("[КАРТА СКРЫТА]", text)
    return API_TOKEN_RE.sub("[ТОКЕН СКРЫТ]", text)


def norm_key(text: str) -> str:
    return text.strip().lower().replace("ё", "е")


def _ru_stem_word(word: str) -> str:
    if word in MOY_FORMS:
        return "мой"
    if len(word) <= 3:
        return word
    stem = word
    for end in RU_ENDINGS:
        if stem.endswith(end) and len(stem) - len(end) >= 3:
            stem = stem[: -len(end)]
            break
    if len(stem) >= 5:
        stem = FLEETING_VOWEL_RE.sub(r"\1", stem)
    return stem


def _ru_stem_sig(text: str) -> tuple[str, ...]:
    words = [w for w in re.split(r"[^a-zа-я0-9]+", norm_key(text)) if w]
    return tuple(_ru_stem_word(w) for w in words)


def norm_dedup_key(text: str) -> str:
    plain = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text))
    plain = re.sub(r"\*\((?:из |последние действия|добавлено из дневника)(?:[^()*]|\([^()]*\))*\)\*", "", plain)
    plain = re.sub(r"^(?:[-*•–]|\d+\.)\s*(?:\[[ xX/\-]\]\s*)?", "", plain)
    plain = re.sub(r"^(?:🟥\s*к|🔴\s*к|🅰️|⏸️?)\s*", "", plain)
    return re.sub(r"[^a-zа-я0-9]+", "", plain)



TASK_FILLER_STEMS = {
    "работ", "вопрос", "задач", "нужн", "необходим", "над", "сдел", "выполн",
    "провест", "подготов", "состав", "оформ", "следующ", "текущ", "дело", "дел",
}
TASK_NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")
TASK_CAP_TOKEN_RE = re.compile(r"\b([А-ЯЁ][а-яё]{3,})\b")


def _strip_task_meta_for_compare(text: str) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    s = re.sub(r"\*\(из\s+[^)]+\)\*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"✅\s*\d{4}-\d{2}-\d{2}", "", s)
    s = re.sub(r"^(?:[-*•–]|\d+\.)\s*(?:\[[ xX/\-]\]\s*)?", "", s.strip())
    s = re.sub(r"^(?:🟥\s*К|🔴\s*К|🅰️|⏸️?|⏰\s*\d{1,2}:\d{2})\s*", "", s.strip())
    return s.strip()


def is_near_duplicate_task(a: str, b: str) -> bool:
    """Детерминированно определяет смысловые дубли задач, защищая разные фамилии и разные числа."""
    ka, kb = norm_dedup_key(a), norm_dedup_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ca, cb = _strip_task_meta_for_compare(a), _strip_task_meta_for_compare(b)
    # Защита чисел (разные суммы, ватты, номера дел не склеивать)
    na, nb = set(TASK_NUM_RE.findall(ca)), set(TASK_NUM_RE.findall(cb))
    if na != nb and (na and nb):
        return False
    # Защита разных имен собственных после ведущей сферы (например Мозгалёвой != Шахинуровой)
    tail_a = ca.split(":", 1)[1] if ":" in ca else ca
    tail_b = cb.split(":", 1)[1] if ":" in cb else cb
    caps_a = {_ru_stem_word(norm_key(w)) for w in TASK_CAP_TOKEN_RE.findall(tail_a)}
    caps_b = {_ru_stem_word(norm_key(w)) for w in TASK_CAP_TOKEN_RE.findall(tail_b)}
    if caps_a and caps_b and not (caps_a & caps_b):
        return False
    sa = {st for st in _ru_stem_sig(ca) if len(st) >= 4 and st not in TASK_FILLER_STEMS}
    sb = {st for st in _ru_stem_sig(cb) if len(st) >= 4 and st not in TASK_FILLER_STEMS}
    if not sa or not sb:
        return False
    min_len = min(len(sa), len(sb))
    if min_len < 3:
        return sa == sb and min_len >= 2
    overlap = len(sa & sb) / min_len
    return overlap >= 0.75


def clean_typography(text: str) -> str:
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    text = re.sub(r"(?<!:):{2}(?!:)", ":", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def enforce_lowercase_after_colon(text: str, extra_proper: set[str] | None = None) -> str:
    proper = DEFAULT_PROPER_NOUNS | ({norm_key(x) for x in extra_proper} if extra_proper else set())

    def repl_word(m: re.Match) -> str:
        w = m.group(2) + m.group(3)
        return m.group(0) if norm_key(w) in proper else (m.group(1) + m.group(2).lower() + m.group(3))

    def repl_single(m: re.Match) -> str:
        return m.group(1) + m.group(2).lower()

    parts = re.split(r"(\[\[[^\]]+\]\])", text)
    for i in range(0, len(parts), 2):
        seg = COLON_CAP_WORD_RE.sub(repl_word, parts[i])
        parts[i] = COLON_CAP_SINGLE_RE.sub(repl_single, seg)
    return "".join(parts)


def lowercase_leading_word(text: str, extra_proper: set[str] | None = None) -> str:
    proper = DEFAULT_PROPER_NOUNS | ({norm_key(x) for x in extra_proper} if extra_proper else set())
    m = re.match(r"^([А-ЯЁ])([а-яё]+)\b", text)
    if m and norm_key(m.group(1) + m.group(2)) not in proper:
        return m.group(1).lower() + m.group(2) + text[m.end() :]
    ms = re.match(r"^([ВСКОУЯАИ])(?=[ \t]+[а-яёА-ЯЁa-zA-Z0-9\[])", text)
    if ms:
        return ms.group(1).lower() + text[1:]
    return text


AUTO_DATE_PROTECT_RE = re.compile(
    r"(" + re.escape(FENCE) + r"[\s\S]*?" + re.escape(FENCE) + r"|`[^`\n]+`|\[\[[^\]]+\]\]|https?://\S+|"
    r"\b[\w.-]+\.(?:pdf|md|py|json|yaml|yml|txt|docx|xlsx|jpg|jpeg|png|webp|mp3|ogg|wav|mp4)\b)",
    flags=re.IGNORECASE,
)


# UNIFIED_CLICKABLE_DATES_V1: единый шаблон кликабельных дат [[дд.мм.гггг]] + исправление битых пробелов [[дд.мм.гггг ]]
SPACED_DATE_WIKILINK_RE = re.compile(r"\[\[\s*(\d{2}\.\d{2}\.\d{4})\s+\]\]|\[\[\s+(\d{2}\.\d{2}\.\d{4})\s*\]\]")
# UNIFIED_CLICKABLE_DATES_V13: защита MD-ссылок [t](u), файлов с расширениями и календарная валидация дат
SAFE_MD_DATE_PROTECT_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`|<!--.*?-->|https?://\S+|!?\[\[[^\]]+\]\]|!?\[[^\]\n]+\]\([^)\n]+\))")
VALID_BARE_DATE_RE = re.compile(r"(?<!\d)((?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\.(?:19|20)\d{2})(?!\d)(?!\.(?:md|pdf|xlsx|xls|docx|doc|png|jpg|jpeg|mp3|ogg|py|json|htm|html|zip|txt)\b)", flags=re.IGNORECASE)


def auto_link_dates(text: str) -> str:
    if not text:
        return text
    fixed = SPACED_DATE_WIKILINK_RE.sub(lambda mm: f"[[{mm.group(1) or mm.group(2)}]]", text)
    parts = SAFE_MD_DATE_PROTECT_RE.split(fixed)
    for i in range(0, len(parts), 2):
        if parts[i]:
            parts[i] = VALID_BARE_DATE_RE.sub(r"[[\1]]", parts[i])
    return "".join(parts)


def _ensure_clickable_dates_core(raw_text: str) -> str:
    """Гарантирует кликабельность всех дат [[дд.мм.гггг]] в теле Markdown-заметки, не трогая YAML frontmatter."""
    if not raw_text:
        return raw_text
    fm, body = split_frontmatter(raw_text)
    linked_body = auto_link_dates(body)
    return (fm + linked_body) if fm else linked_body


def ensure_clickable_dates_in_md(raw_text: str) -> str:
    if not raw_text:
        return raw_text
    res = raw_text
    try:
        from bricks.ru_orthography import convert_verbal_dates_to_clickable
        res = convert_verbal_dates_to_clickable(res)
    except Exception:
        pass
    return _ensure_clickable_dates_core(res)


def parse_note_date(stem: str, date_fmt: str) -> date | None:
    try:
        return datetime.strptime(stem, date_fmt).date()
    except ValueError:
        return None


def strip_code_blocks(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", FENCED_CODE_RE.sub("", text)).strip()


def split_frontmatter(text: str) -> tuple[str, str]:
    stripped = text.lstrip("\ufeff")
    if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
        m = re.match(r"^---\r?\n.*?\r?\n---(?:\r?\n|$)", stripped, flags=re.DOTALL)
        if m:
            return stripped[: m.end()], stripped[m.end() :]
    return "", stripped


def find_outside_fences(text: str, line_re: re.Pattern) -> tuple[int, int, re.Match] | None:
    pos, in_fence = 0, False
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
        elif not in_fence:
            raw = line.rstrip("\r\n")
            m = line_re.search(raw)
            if m:
                return pos, pos + len(raw), m
        pos += len(line)
    return None


def find_section_end(text: str, start_pos: int, level: int) -> int:
    pos, in_fence = start_pos, False
    next_h = re.compile(rf"^#{{1,{level}}}[ \t]+")
    for line in text[start_pos:].splitlines(keepends=True):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
        elif not in_fence and next_h.match(line):
            return pos
        pos += len(line)
    return len(text)


def _read_frontmatter_quick(md_path: Path) -> tuple[list[str], bool]:
    try:
        with md_path.open("rb") as f:
            head = f.read(1500).decode("utf-8-sig", errors="ignore")
    except OSError:
        return [], False
    fm, _ = split_frontmatter(head)
    if not fm:
        return [], False
    try:
        meta = yaml.safe_load(fm.strip().removeprefix("---").removesuffix("---").strip()) or {}
        if not isinstance(meta, dict):
            return [], False
    except yaml.YAMLError:
        return [], False
    if meta.get("private") is True or meta.get("secret") is True:
        return [], True
    raw_tags = meta.get("tags") or meta.get("tag") or []
    tags = [t.strip().lstrip("#") for t in re.split(r"[,\s]+", raw_tags) if t.strip()] if isinstance(raw_tags, str) else (
        [str(t).strip().lstrip("#") for t in raw_tags if t] if isinstance(raw_tags, list) else []
    )
    if any(norm_key(t) in PASSWORD_TAGS for t in tags):
        return [], True
    raw_aliases = meta.get("aliases") or meta.get("alias") or []
    aliases = [raw_aliases.strip()] if isinstance(raw_aliases, str) and raw_aliases.strip() else (
        [str(a).strip() for a in raw_aliases if a] if isinstance(raw_aliases, list) else []
    )
    return aliases, False


@dataclass
class FullVaultIndex:
    stem_by_norm: dict[str, str] = field(default_factory=dict)
    path_by_norm: dict[str, Path] = field(default_factory=dict)
    alias_to_stem: dict[str, str] = field(default_factory=dict)
    aliases_by_stem: dict[str, list[str]] = field(default_factory=dict)
    stem_sig_to_stems: dict[tuple[str, ...], list[str]] = field(default_factory=lambda: defaultdict(list))
    dated_notes: dict[date, Path] = field(default_factory=dict)
    regular_notes: list[tuple[float, Path]] = field(default_factory=list)
    blacklist: set[str] = field(default_factory=set)
    allow_entity_wikilinks: bool = True
    total_indexed: int = 0
    quarantined_count: int = 0

    def _register_sig(self, label: str, canonical: str) -> None:
        sig = _ru_stem_sig(label)
        if sig and canonical not in self.stem_sig_to_stems[sig]:
            self.stem_sig_to_stems[sig].append(canonical)

    def apply_blacklist(self, names: set[str]) -> None:
        self.blacklist = {norm_key(n) for n in names if n and n.strip()}

    @classmethod
    def build(cls, cfg: Config) -> "FullVaultIndex":
        idx = cls(allow_entity_wikilinks=cfg.allow_entity_wikilinks)
        daily_res = cfg.daily_dir.resolve()
        for dirpath, dirnames, filenames in os.walk(cfg.vault_root):
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIR_NAMES and not d.startswith(".")]
            cur_dir = Path(dirpath)
            in_daily = cur_dir.resolve() == daily_res
            for fname in filenames:
                if not fname.lower().endswith(".md"):
                    continue
                md = cur_dir / fname
                stem = md.stem
                if PASSWORD_FILE_RE.search(stem):
                    idx.quarantined_count += 1
                    continue
                try:
                    st = md.stat()
                except OSError:
                    continue
                nk = norm_key(stem)
                note_d = parse_note_date(stem, cfg.date_format)
                if note_d is not None:
                    idx.total_indexed += 1
                    if nk not in idx.stem_by_norm or in_daily:
                        idx.stem_by_norm[nk] = stem
                        idx.path_by_norm[nk] = md
                    if note_d not in idx.dated_notes or in_daily:
                        idx.dated_notes[note_d] = md
                    continue
                if st.st_size == 0:
                    continue
                aliases, quarantined = _read_frontmatter_quick(md)
                if quarantined:
                    idx.quarantined_count += 1
                    continue
                idx.total_indexed += 1
                idx.stem_by_norm.setdefault(nk, stem)
                idx.path_by_norm.setdefault(nk, md)
                idx._register_sig(stem, stem)
                if aliases:
                    idx.aliases_by_stem[stem] = aliases
                    for a in aliases:
                        if not PASSWORD_FILE_RE.search(a):
                            idx.alias_to_stem.setdefault(norm_key(a), stem)
                            idx._register_sig(a, stem)
                idx.regular_notes.append((st.st_mtime, md))
        idx.regular_notes.sort(key=lambda pair: pair[0], reverse=True)
        return idx

    def resolve_link_target(self, raw_target: str, raw_display: str | None) -> str:
        target = raw_target.split("/")[-1].strip()
        display = raw_display.strip() if raw_display else None
        if PASSWORD_FILE_RE.search(target):
            return display or target
        if CALENDAR_LINK_RE.match(target):
            return f"[[{target}|{display}]]" if display and display != target else f"[[{target}]]"
        if not self.allow_entity_wikilinks:
            return display or target
        nk = norm_key(target)
        if nk in self.blacklist:
            return display or target
        canonical = self.stem_by_norm.get(nk) or self.alias_to_stem.get(nk)
        if not canonical:
            sig = _ru_stem_sig(target)
            cands = [c for c in (self.stem_sig_to_stems.get(sig) or []) if norm_key(c) not in self.blacklist]
            if len(cands) == 1:
                # SURNAME_GUARD_V8: не склеивать имя (Иван) с фамилией на -ов/-ев/-ин (Иванов)
                cand0 = cands[0]
                c0_nk = norm_key(cand0)
                if " " not in cand0 and re.match(r"^[А-ЯЁ][а-яё]{2,}(?:ов|ев|ин|ын)$", cand0) and not nk.startswith(c0_nk):
                    canonical = None
                else:
                    canonical = cand0
        if canonical and norm_key(canonical) not in self.blacklist:
            real_path = self.path_by_norm.get(norm_key(canonical))
            if real_path and real_path.exists():
                shown = display or target
                return f"[[{canonical}]]" if shown == canonical else f"[[{canonical}|{shown}]]"
        return display or target

    def reconcile_wikilinks(self, text: str) -> str:
        return WIKILINK_RE.sub(lambda m: self.resolve_link_target(m.group(1), m.group(2)), text)

    def find_note(self, name: str) -> Path | None:
        return self.path_by_norm.get(norm_key(name))

    def format_catalog_section(self, limit: int = 4000) -> str:
        if not self.allow_entity_wikilinks:
            return ""
        titles = [
            f"{md.stem} ({', '.join(self.aliases_by_stem[md.stem])})" if md.stem in self.aliases_by_stem else md.stem
            for _, md in self.regular_notes[:limit]
            if norm_key(md.stem) not in self.blacklist
        ]
        if not titles:
            return ""
        return "### Каталог существующих заметок Obsidian (запрещено выдумывать ссылки вне списка, кроме дат и периодов):\n" + " | ".join(titles)

    def find_relevant_archive_notes(self, query_text: str, exclude_names: set[str], limit: int = 4) -> list[Path]:
        q_norm = norm_key(query_text)
        if not q_norm:
            return []
        scored: list[tuple[int, float, Path]] = []
        for mtime, md in self.regular_notes:
            nk = norm_key(md.stem)
            if nk in exclude_names or nk in self.blacklist or len(nk) < 4:
                continue
            tokens = [t for t in re.split(r"[^a-zа-я0-9]+", nk) if len(t) >= 4]
            if not tokens:
                continue
            hits = sum(1 for t in tokens if t in q_norm)
            if hits > 0 and (nk in q_norm or hits >= min(2, len(tokens))):
                scored.append((hits + (3 if nk in q_norm else 0), mtime, md))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [p for _, _, p in scored[:limit]]


def calendar_names_for_day(day: date, date_fmt: str) -> dict[str, str]:
    cur_mon = day - timedelta(days=day.weekday())
    next_mon = cur_mon + timedelta(days=7)
    nm_y, nm_m = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return {
        "today": day.strftime(date_fmt),
        "tomorrow": (day + timedelta(days=1)).strftime(date_fmt),
        "current_week": f"неделя с {cur_mon.strftime(date_fmt)} по {(cur_mon + timedelta(days=6)).strftime(date_fmt)}",
        "next_week": f"неделя с {next_mon.strftime(date_fmt)} по {(next_mon + timedelta(days=6)).strftime(date_fmt)}",
        "month_plan": f"План на {MONTHS_RU.get(day.month, '')} {day.year}",
        "next_month_plan": f"План на {MONTHS_RU.get(nm_m, '')} {nm_y}",
        "year_plan": f"План на {day.year} год",
        "next_year_plan": f"План на {day.year + 1} год",
    }


# SECOND_BRAIN_COMPACT_V1: детерминированная очистка шума каталога и автодублей прошлых дневников (100% безопасно для аудио)
_CAT_NOISE_RE = re.compile(
    r"^(?:неделя\s+с\s+\d{2}\.\d{2}\.\d{4}|план\s+на\s+|анализ\s+(?:недели|месяца|года)\b|итоги\s+(?:недели|месяца|года)\b|движение\s+финансов\s+в\s+|\d{2}\.\d{2}\.\d{4}(?:\s*[-–]\s*харада)?$|.*(?:handoff|системные\s+инструкции|шаблон|template))",
    flags=re.IGNORECASE,
)
_DAILY_AUTO_SEC_RE = re.compile(
    r"(?m)^#{2,3}[ \t]+[^\n]*(?:Приоритетные задачи на сегодня|Невыполненные задачи дня|Сводка изменений за день|Уведомления)[^\n]*\n[\s\S]*?(?=^#{1,3}[ \t]+|\Z)",
    flags=re.IGNORECASE,
)


def _compact_catalog_section(cat_section: str, max_item_len: int = 48) -> str:
    if not cat_section:
        return cat_section
    parts = cat_section.split("\n", 1)
    if len(parts) < 2:
        return cat_section
    hdr, body = parts[0], parts[1].strip()
    if " | " not in body:
        return cat_section
    kept: list[str] = []
    for item in body.split(" | "):
        it = item.strip()
        if not it:
            continue
        if _CAT_NOISE_RE.match(it):
            continue
        if len(it) > max_item_len:
            continue
        kept.append(it)
    if not kept:
        return cat_section
    return hdr + "\n" + " | ".join(kept)


def _strip_daily_auto_sections(body: str) -> str:
    if not body:
        return ""
    cleaned = _DAILY_AUTO_SEC_RE.sub("", body)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def collect_second_brain_context(cfg: Config, vindex: FullVaultIndex, target_day: date, hint_text: str = "", days_back: int = 3) -> str:
    sections: list[str] = []
    cat = _compact_catalog_section(vindex.format_catalog_section(limit=4000))
    if cat:
        sections.append(cat)
    if cfg.glossary_file.exists() and not PASSWORD_FILE_RE.search(cfg.glossary_file.stem):
        g = redact_passwords_only(cfg.glossary_file.read_text(encoding="utf-8-sig", errors="ignore").strip())[:2500]
        if g:
            sections.append(f"### Личный глоссарий:\n{g}")
    cal = calendar_names_for_day(target_day, cfg.date_format)
    loaded: set[str] = set()
    cascade = []
    for name, lim in (("Цели на 55 лет", 2000), (cal["year_plan"], 1800), (cal["month_plan"], 2500), (cal["current_week"], 2000), (cal["next_week"], 2000)):
        p = vindex.find_note(name)
        if p and p.exists():
            loaded.add(norm_key(p.stem))
            body = redact_passwords_only(strip_code_blocks(split_frontmatter(p.read_text(encoding="utf-8-sig", errors="ignore"))[1]))
            if body:
                cascade.append(f"#### {p.stem}\n{body[:lim]}")
    if cascade:
        sections.append("### Каскад целей и планы:\n" + "\n\n".join(cascade))
    if hint_text.strip():
        rel = []
        for rp in vindex.find_relevant_archive_notes(hint_text, exclude_names=loaded, limit=4):
            body = redact_passwords_only(strip_code_blocks(split_frontmatter(rp.read_text(encoding="utf-8-sig", errors="ignore"))[1]))
            if body:
                rel.append(f"#### [[{rp.stem}]]\n{body[:1200]}")
        if rel:
            sections.append("### Релевантные заметки базы:\n" + "\n\n".join(rel))
    past = sorted(((d, p) for d, p in vindex.dated_notes.items() if d < target_day), key=lambda x: x[0], reverse=True)[:days_back]
    daily_chunks = []
    for d, md in reversed(past):
        body = _strip_daily_auto_sections(redact_passwords_only(strip_code_blocks(split_frontmatter(md.read_text(encoding="utf-8-sig", errors="ignore"))[1])))
        if body:
            daily_chunks.append(f"#### {d.strftime(cfg.date_format)}\n{body[:1400] if len(body) > 1400 else body}")
    if daily_chunks:
        sections.append("### Последние дневники:\n" + "\n\n".join(daily_chunks))
    sections.append(
        "### Точные названия дат и периодов планирования:\n"
        f"- Сегодня: [[{cal['today']}]] ({DAYS_RU[target_day.weekday()]})\n"
        f"- Завтра: [[{cal['tomorrow']}]] ({DAYS_RU[(target_day + timedelta(days=1)).weekday()]})\n"
        f"- Текущая неделя: [[{cal['current_week']}]]\n"
        f"- Следующая неделя: [[{cal['next_week']}]]\n"
        f"- Текущий месяц: [[{cal['month_plan']}]]\n"
        f"- Следующий месяц: [[{cal['next_month_plan']}]]\n"
        f"- Текущий год: [[{cal['year_plan']}]]\n"
        f"- Следующий год: [[{cal['next_year_plan']}]]"
    )
    return "\n\n".join(sections)

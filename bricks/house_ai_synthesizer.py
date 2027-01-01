from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.audio_ai import FatalGeminiError, call_gemini_structured, create_gemini_client
from lego_core import (
    FENCE,
    WIKILINK_RE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    log,
    norm_dedup_key,
    parse_note_date,
    redact_passwords_only,
    sanitize_secret,
    split_frontmatter,
)

OVERRIDES_PATH = BASE_DIR / "config" / "house_gantt_overrides.json"
CACHE_PATH = BASE_DIR / "handoff" / "house_ai_cache.json"
PLAN_JSON_PATH = BASE_DIR / "handoff" / "house_master_plan.json"
REPORT_MD_PATH = BASE_DIR / "handoff" / "house_master_plan.md"
REPORT_HTML_PATH = BASE_DIR / "handoff" / "house_gantt.html"
REPORT_XLSX_PATH = BASE_DIR / "handoff" / "house_gantt.xlsx"
LOCK_PATH = BASE_DIR / "handoff" / ".house_ai_synthesizer.lock"

GANTT_START = "<!-- HOUSE_GANTT_START -->"
GANTT_END = "<!-- HOUSE_GANTT_END -->"
AI_TIMEOUT_MS = 90_000
MAX_BATCH_CHARS = 18_000
MAX_BATCH_DATES = 28
MIN_YEAR = 2020

PREFILTER_NOISE_RE = re.compile(
    r"(?:гребенюк|разбор\w*\s*-\s*девушка|млн\.?\s*руб\.?\s*в\s*год|"
    r"\bдтп\b|протокол\s+дтп|пзго|фссп|гуфссп|пристав\w*|исполнительн\w*\s+производ|"
    r"савчука|показания\s+счетчиков|хвс|гвс|замена\s+масла|маслян\w*\s+фильтр|"
    r"аккор\w*|шистов\w*|автосервис|правый\s+поворот|тормозн\w*|бензонасос|"
    r"тренажерн\w*\s+зал|спортивн\w*\s+зал|neuro\s*nation|обливан\w*|"
    r"сливочн\w*\s+масл|растительн\w*\s+масл|подсолнечн\w*\s+масл|"
    r"успел\s+переодеться|надел\s+сегодня\s+сапоги|наелся\s+мяса|позаимствовал\s+их\s+у|"
    r"obsidian|telegram|нейросет\w*|api\s+ключ|должностн\w*\s+инструкц)",
    flags=re.IGNORECASE,
)

HOUSE_BROAD_RE = re.compile(
    r"\b(?:мой\s+дом|моего\s+дома|сруб\w*|тарас\w*|шкант\w*|нагел\w*|джут\w*|фундамент\w*|подвал\w*|погреб\w*|"
    r"блок\w*\s+(?:из\s+подвал|между\s+блок)|гаражн\w*\s+ворот|утеплен\w*\s+(?:ворот|подвал|пол|потолок|дом)|"
    r"штор\w*\s+(?:на\s+ворот|над\s+ворот)|секц\w*\s+на\s+забор|белобородов\w*|забор\w*|ворот[аы]\b|калитк\w*|"
    r"стропил\w*|обрешетк\w*|кровл\w*|крыш\w*|террас\w*|веранд\w*|крыльц\w*|обсад\w*|окосячк\w*|"
    r"окн[ао]\b|стеклопакет\w*|входн\w*\s+двер|межкомнатн\w*\s+двер|конопатк\w*|теплый\s+шов|шлифовк\w*|"
    r"rubio|monocoat|торц\w*\s+(?:бр|сруб)|фрезер\w*|циркуляр\w*|клей\s+titan|фальшпол\w*|мембран\w*|"
    r"чистов\w*\s+пол|чернов\w*\s+пол|лаг\w*\s+пол|усадк\w*|септик\w*|канализац\w*|скважин\w*|колодц\w*|"
    r"водоснабж\w*|газификац\w*|газов\w*|газ\b|котельн\w*|котел\b|отоплен\w*|дымоход\w*|вентиляц\w*|"
    r"электрощит\w*|проводк\w*|заземлен\w*|розетк\w*|отмостк\w*|ливневк\w*|каток\w*|выравнив\w*\s+участ|"
    r"доск\w*\s+пол|плинтус\w*|наличник\w*|вагонк\w*|потолок|гардеробн\w*|лестниц\w*)\b",
    flags=re.IGNORECASE,
)

DATE_LINE_START_RE = re.compile(
    r"^\s*(?:[-*–•]\s*)?(?:\[\[(?:[^\]|]*/)?(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]+)?\]\]|(?<!\d)(\d{2}\.\d{2}\.\d{4})(?!\d))"
)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
CALENDAR_STEM_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$|^(?:неделя с |план на |анализ неделя)", re.I)
CONFIRM_CHECK_RE = re.compile(
    r"^\s*[-*–•]\s+\[([xX])\]\s+.*\[stage:([a-zA-Z0-9_]+)=(done|in_progress|planned|blocked|skip)\]",
)
SKIP_SECTIONS = ("уведомления обработки", "сводка изменений", "исчерпывающий ответ")
SKIP_STEMS = {
    "машин", "автосервис", "обслуживание машины", "требуется сделать в машине", "бенз",
    "савчука", "коммунальные платежи", "фссп", "исполнительные производства",
    "финансовый учет", "пзго", "архитектор", "системные инструкции lego",
    "контроль и отложенные задачи", "зарплата на пзго", "мои правовые и судебные дела",
}
SKIP_PARTS = ("харада", "парол", "аккаунт", "дневник", "шаблон", "промпт")


class ExtractedHouseFact(BaseModel):
    is_house_construction: bool = Field(description="True только если факт относится к строительству, ремонту, инженерии, участку или воротам ЛИЧНОГО дома владельца")
    date_str: str = Field(description="Дата события строго дд.мм.гггг (не позже сегодняшней даты)")
    stage_hint: str = Field(description="Короткий ключ этапа на русском (например: Фундамент, Подвал и блоки, Сруб, Кровля, Окна и двери, Газификация, Скважина, Отопление, Электрика, Пол, Потолок, Отделка зала, Веранда/терраса, Забор и секции, Утепление гаражных ворот, Участок)")
    business_fact: str = Field(description="Лаконичная деловая формулировка сути работы/решения БЕЗ эмоций, еды, одежды, поездок и имен случайных посетителей")
    status: Literal["done", "in_progress", "planned", "blocked", "unclear"] = Field(description="done - реально выполнено; in_progress - начато/частично; planned - нужно сделать в будущем (включая 'буду делать', 'нужно докупить'); blocked - уперлось в препятствие; unclear - неясно")
    prerequisite_hint: str = Field(default="", description="Если указано, от чего зависит работа, запиши кратко; иначе пусто")


class HouseBatchExtraction(BaseModel):
    facts: list[ExtractedHouseFact] = Field(default_factory=list)


class StagePlanItem(BaseModel):
    stage_id: str = Field(description="Устойчивый латинский ID в snake_case (project, foundation, basement_blocks, timber_frame, roof, windows_doors, gasification, well_water, septic, electricity, heating_boiler, floor_base, floor_finish, ceiling, hall_finish, terrace_veranda, fence_sections, garage_gate_insulation, landscaping, commissioning)")
    phase: str = Field(description="Крупная фаза с номером (например: '1. Проект и участок', '2. Фундамент и подвал', '3. Коробка, кровля и усадка', '4. Тепловой контур (окна, двери, утепление)', '5. Инженерия и газификация', '6. Внутренняя отделка', '7. Забор, ворота и благоустройство', '8. Ввод в эксплуатацию')")
    title: str = Field(description="Деловое точное название этапа")
    executive_summary: str = Field(description="2-3 предложения на профессиональном инженерно-деловом языке: обобщение текущего состояния этапа (БЕЗ цитирования дневника)")
    status: Literal["done", "in_progress", "planned", "blocked", "needs_confirm", "skip"] = Field(description="done - завершено; in_progress - в работе; planned - готово к планированию; blocked - заблокировано предшествующими этапами; needs_confirm - не хватает подтверждения")
    priority: Literal["ready_now", "prepare", "blocked", "needs_confirm", "done"] = Field(description="Операционный приоритет на текущую дату")
    start_date_str: str = Field(description="Фактическая дата начала (дд.мм.гггг) или ориентир для будущих работ")
    end_date_str: str = Field(description="Фактическая дата окончания (дд.мм.гггг, для done НЕ позже сегодняшней даты!) или прогноз для будущих")
    depends_on: list[str] = Field(default_factory=list, description="Список точных stage_id, которые ОБЯЗАТЕЛЬНО должны быть выполнены ДО начала этого этапа")
    prerequisite_summary: str = Field(description="Деловая формулировка в стиле 'требуется: установка окон и дверей, готовность котельной и вентиляции...' либо 'все предварительные условия выполнены'")
    completed_items: list[str] = Field(default_factory=list, description="Обобщенные деловые пункты того, что УЖЕ выполнено на этапе (с датой/годом, если известно)")
    remaining_items: list[str] = Field(default_factory=list, description="Конкретные следующие операции, которые необходимо выполнить")
    confirm_question: str = Field(default="", description="Если status='needs_confirm' - короткий конкретный вопрос с ответом Да/Нет; иначе пусто")


class RoadmapStep(BaseModel):
    step_order: int = Field(description="Порядковый номер шага от 1")
    stage_id: str = Field(description="Точный stage_id из массива stages")
    stage_title: str = Field(description="Название этапа")
    readiness: Literal["ready_now", "needs_confirm", "blocked", "prepare"] = Field(description="Готовность на сегодня")
    required_before_text: str = Field(description="Что требуется выполнить ДО этого шага")
    next_step_unlocked: str = Field(description="Какой следующий этап разблокируется после завершения")


class HouseMasterPlanOutput(BaseModel):
    project_title: str = Field(default="Строительство деревянного дома (с 2020 г.)")
    overall_executive_summary: str = Field(description="Целостное деловое резюме хода строительства (3-5 предложений)")
    stages: list[StagePlanItem] = Field(default_factory=list)
    execution_roadmap: list[RoadmapStep] = Field(default_factory=list, description="Упорядоченная последовательность оставшихся этапов и зависимостей")


class _FileLock:
    def __init__(self, path: Path, wait_sec: float = 15.0):
        self.path, self.wait_sec, self._fd = path, wait_sec, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            import msvcrt
            dl = time.monotonic() + self.wait_sec
            while True:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= dl:
                        os.close(self._fd); self._fd = None
                        raise RuntimeError(f"Процесс уже запущен ({self.path.name})") from exc
                    time.sleep(0.5)
        return self

    def __exit__(self, *_):
        if self._fd is not None:
            if os.name == "nt":
                import msvcrt
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET); msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(self._fd); self._fd = None


def _load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else default
    except (OSError, json.JSONDecodeError, ValueError):
        return default


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _strip_gantt_block(body: str) -> str:
    return re.sub(rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}", "", body or "")


def _is_house_note(p: Path | None) -> bool:
    if not p or not p.exists() or not p.is_file():
        return False
    low = p.stem.strip().lower()
    return low not in SKIP_STEMS and not CALENDAR_STEM_RE.search(p.stem) and not any(k in low for k in SKIP_PARTS)


def _discover_house_notes(vindex: FullVaultIndex, max_depth: int = 3) -> tuple[Path | None, list[Path]]:
    hub = vindex.find_note("Мой дом")
    hub = hub if (hub and hub.exists()) else None
    notes, seen, q = [], set(), deque()

    def push(p: Path | None, d: int) -> None:
        if _is_house_note(p) and p.resolve() not in seen:
            seen.add(p.resolve()); notes.append(p)
            if d < max_depth:
                q.append((p, d))

    push(hub, 0)
    for st in (
        "пол", "зал", "Сруб", "Тарасково", "Направляющая для фрезера", "подвал",
        "Терраса", "Веранда", "Ворота", "Забор", "Газификация", "Газ", "Скважина", "Котельная", "Отопление",
    ):
        push(vindex.find_note(st), 1)
    name_rx = re.compile(
        r"пол|зал|дом|доск|клей|фрезер|крыш|окн|двер|участ|сруб|террас|веранд|ворот|забор|подвал|"
        r"газ|скваж|котельн|отопл|септик|бань|лестн|потолок|плинтус|наличн|утепл|электр|вентиляц",
        re.I,
    )
    while q and len(notes) < 140:
        cur, depth = q.popleft()
        try:
            body = _strip_gantt_block(split_frontmatter(cur.read_text(encoding="utf-8-sig", errors="ignore"))[1])
        except OSError:
            continue
        in_f = False
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_f = not in_f; continue
            if in_f:
                continue
            for m in WIKILINK_RE.finditer(ln):
                t = m.group(1).split("/")[-1].strip()
                if not t or CALENDAR_STEM_RE.search(t):
                    continue
                cand = vindex.find_note(t)
                if not _is_house_note(cand):
                    continue
                if depth >= 1 and not ("мой дом" in str(cand).lower() or "дом" in cand.parent.name.lower() or name_rx.search(cand.stem)):
                    continue
                push(cand, depth + 1)
                if len(notes) >= 140:
                    return hub, notes
    return hub, notes


def collect_house_excerpts(cfg, vindex: FullVaultIndex) -> tuple[dict[str, list[str]], list[Path], Path | None]:
    today = date.today()
    hub, sources = _discover_house_notes(vindex, max_depth=3)
    buckets: dict[str, list[str]] = defaultdict(list)
    seen_global: set[str] = set()

    def scan(p: Path, def_day: date | None, is_diary: bool) -> None:
        try:
            raw_body = split_frontmatter(p.read_text(encoding="utf-8-sig", errors="ignore"))[1]
            body = redact_passwords_only(_strip_gantt_block(raw_body))
        except OSError:
            return
        in_f, skip_s = False, False
        act_dt = def_day
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_f = not in_f; continue
            if in_f:
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                skip_s = any(k in hm.group(2).lower() for k in SKIP_SECTIONS); continue
            if skip_s or not ln.strip():
                continue
            if not is_diary:
                dm = DATE_LINE_START_RE.match(ln)
                if dm:
                    pd = parse_note_date(dm.group(1) or dm.group(2), cfg.date_format)
                    if pd and MIN_YEAR <= pd.year and pd <= today:
                        act_dt = pd
                    else:
                        act_dt = None
            plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), ln).strip()
            if len(plain) < 10 or PREFILTER_NOISE_RE.search(plain):
                continue
            if is_diary and not HOUSE_BROAD_RE.search(plain):
                continue
            if not is_diary and re.match(r"^\s*\[\[[^\]]+\]\]\s*$", ln):
                continue
            dk = norm_dedup_key(plain)
            if not dk or dk in seen_global:
                continue
            seen_global.add(dk)
            key = act_dt.strftime("%Y-%m-%d") if act_dt else f"note:{p.stem}"
            label = f"[{p.stem}] {plain[:360]}" if not is_diary else plain[:360]
            buckets[key].append(label)

    for np in sources:
        scan(np, None, False)
    for day, mdp in sorted(vindex.dated_notes.items()):
        if MIN_YEAR <= day.year and day <= today:
            scan(mdp, day, True)

    return dict(buckets), sources, hub


def _build_extraction_batches(excerpts: dict[str, list[str]]) -> list[tuple[str, str]]:
    keys = sorted(excerpts.keys())
    batches, cur_keys, cur_lines, cur_len = [], [], [], 0
    for k in keys:
        if k.startswith("note:"):
            head = f"=== Заметка: {k[5:]} ==="
        else:
            d = date.fromisoformat(k)
            head = f"=== Дата: {d.strftime('%d.%m.%Y')} ==="
        blk = head + "\n" + "\n".join(f"- {x}" for x in excerpts[k])
        if cur_lines and (cur_len + len(blk) > MAX_BATCH_CHARS or len(cur_keys) >= MAX_BATCH_DATES):
            batches.append((f"{cur_keys[0]}..{cur_keys[-1]}", "\n\n".join(cur_lines)))
            cur_keys, cur_lines, cur_len = [], [], 0
        cur_keys.append(k)
        cur_lines.append(blk)
        cur_len += len(blk)
    if cur_lines:
        batches.append((f"{cur_keys[0]}..{cur_keys[-1]}", "\n\n".join(cur_lines)))
    return batches


def _pass1_extract_facts_ai(gemini, cfg, excerpts: dict[str, list[str]], reset_cache: bool = False) -> list[dict]:
    today_str = date.today().strftime(cfg.date_format)
    batches = _build_extraction_batches(excerpts)
    cache = {"schema": 1, "batches": {}} if reset_cache else _load_json(CACHE_PATH, {"schema": 1, "batches": {}})
    if not isinstance(cache.get("batches"), dict):
        cache = {"schema": 1, "batches": {}}

    sys_prompt = f"""
Ты - главный инженер ПТО и технический аналитик строительства частного деревянного дома (сруб, с 2020 года).
Текущая дата: {today_str}.
Задача: извлечь из заметок и дневников ТОЛЬКО реальные строительные, инженерные, закупочные и проектные факты по ЛИЧНОМУ дому владельца.

Строгие правила JSON HouseBatchExtraction:
1. ИГНОРИРУЙ все, что не относится к личному дому:
   - бизнес-разборы и видео YouTube (например Гребенюк, "девушка зарабатывает 5 млн на воротах"),
   - работа на заводе ПЗГО, ДТП на проходной/воротах завода,
   - личные эмоции, еда, одежда, сапоги, поездки, сон, имена гостей без технической сути.
2. НЕ путай "работу с полом/мембраной над гаражными воротами" с этапом "Забор и ворота" - правильно называй stage_hint ("Пол и перекрытия" vs "Забор и секции" vs "Утепление гаражных ворот и подвала").
3. Особое внимание уделяй этапам: газификация, котельная, вентиляция, скважина, септик, окна и двери, фундамент и вывоз/выставление блоков из подвала, сруб, кровля, усадка, шлифовка/Rubio Monocoat, полы (клей Titan, фальшпол, мембрана), потолки, зал, веранда/терраса, забор (секции и столбы, Белобородов), утепление ворот и штора для подвала.
4. Переписывай business_fact на сухом профессиональном деловом языке (1 короткое предложение без лишних слов и цитирования дневника).
5. Правильно определяй status:
   - "буду делать", "надо", "нужно докупить", "хочу" -> СТРОГО planned (НЕ done!);
   - реально выполнено ("залил", "смонтировал", "переделал") -> done (если "решил вопрос, нужно докупать 5 секций" -> status=planned!);
   - частичное или текущее -> in_progress;
   - указано ограничение/зависимость -> blocked и заполни prerequisite_hint.
6. Дата date_str строго дд.мм.гггг и не позже {today_str}. Без длинного тире и двойных двоеточий.
""".strip()

    all_facts: list[dict] = []
    cached_hits = 0
    for idx, (span_lbl, text_blob) in enumerate(batches, start=1):
        b_hash = hashlib.sha256(f"v5|{text_blob}".encode("utf-8")).hexdigest()[:16]
        if b_hash in cache["batches"]:
            recs = cache["batches"][b_hash]
            cached_hits += 1
            print(f"  [ИИ-ИЗВЛЕЧЕНИЕ {idx}/{len(batches)}] {span_lbl} [кэш: {len(recs)} фактов]", flush=True)
        else:
            print(f"  [ИИ-ИЗВЛЕЧЕНИЕ {idx}/{len(batches)}] {span_lbl} -> запрос Gemini...", flush=True)
            try:
                out = call_gemini_structured(
                    gemini, cfg, sys_prompt,
                    [f"Извлеки только реальные строительные факты по личному дому (не позже {today_str}):\n\n{text_blob}"],
                    HouseBatchExtraction,
                )
            except FatalGeminiError:
                raise
            except Exception as exc:
                raise RuntimeError(f"Сбой Gemini на пакете {idx}/{len(batches)} (кэш сохранен в {CACHE_PATH.name}): {sanitize_secret(str(exc))}") from exc
            recs = [f.model_dump() for f in out.facts if f.is_house_construction and f.business_fact.strip()]
            cache["batches"][b_hash] = recs
            _save_json(CACHE_PATH, cache)
            print(f"    -> выделено {len(recs)} тех. фактов", flush=True)

        for r in recs:
            if not r.get("is_house_construction", True):
                continue
            d_raw = str(r.get("date_str") or "").strip()
            dt = parse_note_date(d_raw, cfg.date_format)
            if dt and dt > date.today():
                dt = date.today()
            all_facts.append({
                "date_str": dt.strftime(cfg.date_format) if dt else "",
                "date_iso": dt.isoformat() if dt else "",
                "stage_hint": str(r.get("stage_hint") or "").strip(),
                "business_fact": str(r.get("business_fact") or "").strip(),
                "status": str(r.get("status") or "unclear").strip(),
                "prerequisite_hint": str(r.get("prerequisite_hint") or "").strip(),
            })

    print(f"[HOUSE_AI] Шаг 1 завершен: фактов={len(all_facts)}, из кэша={cached_hits}/{len(batches)} пакетов.", flush=True)
    return all_facts


def _pass2_synthesize_master_plan(gemini, cfg, facts: list[dict], overrides: dict) -> dict:
    today = date.today()
    today_str = today.strftime(cfg.date_format)
    facts_sorted = sorted(facts, key=lambda x: (x["date_iso"] or "0000-00-00"))
    lines = []
    for f in facts_sorted:
        d_s = f["date_str"] or "без даты"
        pre = f" [зависимость: {f['prerequisite_hint']}]" if f["prerequisite_hint"] else ""
        lines.append(f"- {d_s} | {f['stage_hint']} | {f['status']} | {f['business_fact']}{pre}")
    facts_blob = "\n".join(lines)
    if len(facts_blob) > 55_000:
        facts_blob = facts_blob[-55_000:]

    ov_map = dict(overrides.get("overrides") or {})
    ov_text = json.dumps(ov_map, ensure_ascii=False) if ov_map else "ручных переопределений пока нет"

    sys_prompt = f"""
Ты - ведущий руководитель строительных проектов (деревянное домостроение, сруб с 2020 года) и системный архитектор.
Текущая дата: {today_str}.

Задача: на основе очищенных строительных фактов (2020-2026) построить целостную, деловую, инженерно точную **диаграмму Ганта и дорожную карту оставшихся работ**.

КРИТИЧЕСКИ ВАЖНЫЕ ТРЕБОВАНИЯ:
1. ОБОБЩАЙ, а не перепечатывай дневник! В completed_items и remaining_items пиши четкие деловые формулировки.
2. ОБЯЗАТЕЛЬНО учитывай подтвержденные владельцем переопределения (SSOT):
   {ov_text}
3. ОБЯЗАТЕЛЬНО выдели ключевые реальные системы и этапы строительства деревянного дома (включая обнаруженные в фактах): проект, земляные работы/фундамент, подвал и блоки, коробка сруба, кровля, усадка, **окна и двери**, **скважина и водоснабжение**, септик/канализация, электрика, вентиляция/котельная, **газификация**, отопление, утепление и черновой пол, чистовой пол (включая работы над гаражными воротами/гардеробной), потолки, отделка зала и столярка, веранда/терраса, **забор и дополнительные секции**, **утепление гаражных ворот и штора для сохранения тепла в подвале**, благоустройство участка, ввод в эксплуатацию.
4. ЖЕСТКАЯ ЛОГИКА ДАТ:
   - Для status="done" end_date_str СТРОГО не позже {today_str} (никаких 2027 годов на завершенных работах!).
   - Ранние этапы (проект, фундамент, сруб, кровля) ставь в реальные исторические годы (2020-2025), опираясь на факты.
   - Невыполненные уличные/земельные/газовые работы планируй на подходящий период 2026-2027.
5. ЦЕПОЧКА ЗАВИСИМОСТЕЙ И ПОСЛЕДОВАТЕЛЬНОСТЬ:
   - Для КАЖДОГО незавершенного этапа явно пропиши depends_on (точные stage_id) и prerequisite_summary в деловом стиле:
     пример: "требуется: установка окон и дверей, подготовка помещения котельной и вентиляции, подводка электрики"
   - В execution_roadmap выстрой ПРОНУМЕРОВАННУЮ последовательность действий с сегодняшнего дня (что делать сейчас -> что подтвердить -> что разблокируется далее -> финальная сдача).
6. ЕСЛИ статус этапа нельзя однозначно установить по фактам, ставь status="needs_confirm" и пиши короткий вопрос Да/Нет в confirm_question.
7. Без длинного тире (только дефис " - "), без двойных двоеточий, после двоеточия со строчной буквы. Даты строго дд.мм.гггг.
""".strip()

    print("[HOUSE_AI] Шаг 2: синтез профессионального мастер-плана и дорожной карты зависимостей...", flush=True)
    out = call_gemini_structured(
        gemini, cfg, sys_prompt,
        [f"Обобщи факты строительства дома (2020 - {today_str}) в мастер-план и дорожную карту:\n\n{facts_blob}"],
        HouseMasterPlanOutput,
    )
    return out.model_dump()


def sanitize_and_apply_overrides(plan: dict, overrides: dict, today: date | None = None) -> dict:
    ref_today = today or date.today()
    ov_map = dict(overrides.get("overrides") or {})
    raw_stages = [dict(s) for s in (plan.get("stages") or []) if isinstance(s, dict) and s.get("stage_id")]

    seen_ids: set[str] = set()
    stages: list[dict] = []
    for s in raw_stages:
        sid = re.sub(r"[^a-zA-Z0-9_]+", "_", str(s["stage_id"]).strip().lower()).strip("_")
        if not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        s["stage_id"] = sid
        ov = ov_map.get(sid) or {}
        ov_st = str(ov.get("status") or "").strip().lower()
        if ov_st in ("done", "in_progress", "planned", "blocked", "needs_confirm", "skip"):
            s["status"] = ov_st
            s["priority"] = "done" if ov_st == "done" else ("ready_now" if ov_st in ("in_progress", "planned") else ("needs_confirm" if ov_st == "needs_confirm" else "blocked"))
            s["confirm_question"] = "" if ov_st != "needs_confirm" else s.get("confirm_question", "")
            s["status_override"] = True
        else:
            s["status_override"] = False

        st_dt = parse_note_date(str(ov.get("start") or s.get("start_date_str") or ""), "%d.%m.%Y")
        en_dt = parse_note_date(str(ov.get("end") or s.get("end_date_str") or ""), "%d.%m.%Y")
        if s["status"] == "done":
            if en_dt and en_dt > ref_today:
                en_dt = ref_today
            if st_dt and st_dt > ref_today:
                st_dt = en_dt - timedelta(days=14) if en_dt else ref_today - timedelta(days=14)
            if not en_dt and st_dt:
                en_dt = min(ref_today, st_dt + timedelta(days=14))
            if not st_dt and en_dt:
                st_dt = en_dt - timedelta(days=14)
        if not st_dt:
            st_dt = date(2020, 5, 1) if s["status"] == "done" else ref_today
        if not en_dt or en_dt < st_dt:
            en_dt = st_dt + timedelta(days=14)

        s["start_date_str"] = st_dt.strftime("%d.%m.%Y")
        s["end_date_str"] = en_dt.strftime("%d.%m.%Y")
        s["start_iso"] = st_dt.isoformat()
        s["end_iso"] = en_dt.isoformat()
        stages.append(s)

    valid_ids = {s["stage_id"] for s in stages}
    smap = {s["stage_id"]: s for s in stages}
    for s in stages:
        s["depends_on"] = [d for d in (s.get("depends_on") or []) if d in valid_ids and d != s["stage_id"]]

    for s in stages:
        if s["status"] in ("done", "skip"):
            continue
        unmet = [smap[d]["title"] for d in s["depends_on"] if smap[d]["status"] not in ("done", "skip")]
        if unmet and s["status"] in ("planned", "blocked"):
            s["status"] = "blocked"
            s["priority"] = "blocked"
            s["prerequisite_summary"] = "требуется сначала: " + ", ".join(unmet)
        elif not unmet and s["status"] == "blocked":
            s["status"] = "planned"
            s["priority"] = "ready_now"
            s["prerequisite_summary"] = "все предварительные этапы выполнены - готово к запуску"

    roadmap = []
    seen_rm: set[str] = set()
    for step in (plan.get("execution_roadmap") or []):
        sid = str(step.get("stage_id") or "").strip().lower()
        if sid not in smap or sid in seen_rm:
            continue
        st_obj = smap[sid]
        if st_obj["status"] in ("done", "skip"):
            continue
        seen_rm.add(sid)
        unmet = [smap[d]["title"] for d in st_obj["depends_on"] if smap[d]["status"] not in ("done", "skip")]
        readiness = "needs_confirm" if st_obj["status"] == "needs_confirm" else ("blocked" if unmet else "ready_now")
        req_text = ("требуется: " + ", ".join(unmet)) if unmet else (step.get("required_before_text") or "предварительных блокеров нет - можно выполнять")
        roadmap.append({
            "step_order": len(roadmap) + 1,
            "stage_id": sid,
            "stage_title": st_obj["title"],
            "readiness": readiness,
            "required_before_text": req_text,
            "next_step_unlocked": str(step.get("next_step_unlocked") or "").strip(),
        })

    for s in stages:
        if s["status"] not in ("done", "skip") and s["stage_id"] not in seen_rm:
            unmet = [smap[d]["title"] for d in s["depends_on"] if smap[d]["status"] not in ("done", "skip")]
            readiness = "needs_confirm" if s["status"] == "needs_confirm" else ("blocked" if unmet else "ready_now")
            roadmap.append({
                "step_order": len(roadmap) + 1,
                "stage_id": s["stage_id"],
                "stage_title": s["title"],
                "readiness": readiness,
                "required_before_text": ("требуется: " + ", ".join(unmet)) if unmet else "все зависимости закрыты - можно запускать",
                "next_step_unlocked": "",
            })

    return {
        "updated_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
        "project_title": str(plan.get("project_title") or "Строительство деревянного дома (с 2020 г.)"),
        "overall_executive_summary": str(plan.get("overall_executive_summary") or "").strip(),
        "stages": stages,
        "execution_roadmap": roadmap,
    }


def sync_confirmations_from_obsidian(cfg, vindex: FullVaultIndex) -> int:
    hub = vindex.find_note("Мой дом")
    if not hub or not hub.exists():
        return 0
    raw = hub.read_text(encoding="utf-8-sig", errors="ignore")
    ov_data = _load_json(OVERRIDES_PATH, {"comment": "Подтвержденные статусы этапов дома (SSOT)", "overrides": {}})
    ov_map = dict(ov_data.get("overrides") or {})
    applied = 0

    for ln in raw.splitlines():
        m = CONFIRM_CHECK_RE.match(ln)
        if not m:
            continue
        _, sid, new_status = m.group(1), m.group(2).strip().lower(), m.group(3).strip().lower()
        cur = dict(ov_map.get(sid) or {})
        if cur.get("status") != new_status:
            cur["status"] = new_status
            cur["confirmed_at"] = date.today().strftime(cfg.date_format)
            ov_map[sid] = cur
            applied += 1

    if applied:
        ov_data["overrides"] = ov_map
        _save_json(OVERRIDES_PATH, ov_data)
        log.info("[HOUSE_AI] Подтверждения из Obsidian сохранены в %s: %d шт.", OVERRIDES_PATH.name, applied)
    return applied


def _clean_mmd(text: str, max_len: int = 50) -> str:
    s = re.sub(r"\s+", " ", (text or "").replace(":", " -").replace(";", ",").replace("#", "").replace('"', "'")).strip()
    return (s[: max_len - 3].rstrip() + "...") if len(s) > max_len else s


def render_mermaid(plan: dict) -> str:
    lines = ["```mermaid", "gantt", f"    title {_clean_mmd(plan['project_title'], 78)}", "    dateFormat YYYY-MM-DD", "    axisFormat %m.%Y", "    todayMarker on"]
    cur_ph = ""
    for s in plan["stages"]:
        if s["status"] == "skip":
            continue
        ph = s.get("phase") or "Этапы"
        if ph != cur_ph:
            cur_ph = ph; lines.append(f"    section {_clean_mmd(ph, 52)}")
        tag = {"done": "done, ", "in_progress": "active, ", "blocked": "crit, ", "needs_confirm": "active, "}.get(s["status"], "")
        lines.append(f"    {_clean_mmd(s['title'], 50)} :{tag}{s['stage_id']}, {s['start_iso']}, {s['end_iso']}")
    lines.append("```")
    return "\n".join(lines)


def render_markdown_report(plan: dict) -> str:
    stages = [s for s in plan["stages"] if s["status"] != "skip"]
    cnt = defaultdict(int)
    for s in stages:
        cnt[s["status"]] += 1

    lines = [
        GANTT_START,
        f"## 🏗️ Мастер-план, дорожная карта и Гант дома (обновлено {plan['updated_at']})",
        f"– сводка по {len(stages)} этапам: выполнено {cnt['done']}, в работе {cnt['in_progress']}, готово к плану {cnt['planned']}, заблокировано {cnt['blocked']}, требуют подтверждения {cnt['needs_confirm']}",
        f"– резюме: {plan['overall_executive_summary']}",
        "",
        "### 1. Последовательность выполнения оставшихся этапов (зависимости)",
    ]
    rm_labels = {"ready_now": "готово к запуску", "needs_confirm": "уточнить статус", "blocked": "заблокировано", "prepare": "подготовиться"}
    for st in plan["execution_roadmap"]:
        unl = f" -> открывает: {st['next_step_unlocked']}" if st.get("next_step_unlocked") else ""
        lines.append(f"– {st['step_order']}. **{st['stage_title']}** ({rm_labels.get(st['readiness'], st['readiness'])}): {st['required_before_text']}{unl}")

    confirm_list = [s for s in stages if s["status"] == "needs_confirm"]
    lines.extend(["", "### 2. Подтверждение спорных этапов (отметьте [x] и запустите --sync-confirm)"])
    if confirm_list:
        lines.append("– поставьте галочку прямо в Obsidian и выполните: `python C:\\ObsidianSync\\bricks\\house_ai_synthesizer.py --sync-confirm` (0 токенов API)")
        for s in confirm_list:
            q = s.get("confirm_question") or f"Завершен ли этап «{s['title']}»?"
            lines.append(f"- [ ] **Выполнено:** {s['title']} ({q}) [stage:{s['stage_id']}=done]")
            lines.append(f"- [ ] **В работе / не закончено:** {s['title']} [stage:{s['stage_id']}=in_progress]")
            lines.append(f"- [ ] **Исключить (не требуется):** {s['title']} [stage:{s['stage_id']}=skip]")
    else:
        lines.append("– все этапы подтверждены, спорных вопросов нет")

    lines.extend(["", "### 3. Диаграмма Ганта (Mermaid)", render_mermaid(plan), "", "### 4. Деловое обобщение по каждому этапу"])
    st_ru = {"done": "выполнено", "in_progress": "в работе", "planned": "план", "blocked": "заблокировано", "needs_confirm": "требует подтверждения"}
    cur_ph = ""
    for s in stages:
        if s["phase"] != cur_ph:
            cur_ph = s["phase"]; lines.append(f"#### {cur_ph}")
        lines.append(f"– **{s['title']}** | {st_ru.get(s['status'], s['status'])} | {s['start_date_str']} - {s['end_date_str']}")
        lines.append(f"  – суть этапа: {s['executive_summary']}")
        lines.append(f"  – условия старта: {s['prerequisite_summary']}")
        if s.get("completed_items"):
            lines.append("  – выполнено:")
            for c in s["completed_items"]:
                lines.append(f"    – [x] {c}")
        if s.get("remaining_items"):
            lines.append("  – требуется выполнить:")
            for r in s["remaining_items"]:
                lines.append(f"    – [ ] {r}")
    lines.extend(["", GANTT_END])
    return "\n".join(lines).rstrip() + "\n"


def render_html(plan: dict, today: date) -> str:
    payload = json.dumps(plan, ensure_ascii=False).replace("</", "<\\/")
    today_iso = today.isoformat()
    today_str = today.strftime("%d.%m.%Y")
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(plan['project_title'])}</title><style>
:root{{--done:#15803d;--inprog:#d97706;--planned:#2563eb;--blocked:#64748b;--confirm:#b91c1c}}
*{{box-sizing:border-box}}body{{font-family:"Segoe UI",Arial,sans-serif;margin:14px;background:#f3f4f6;color:#1f2937}}
.wrap{{max-width:1520px;margin:0 auto;background:#fff;border:1px solid #d1d5db;border-radius:12px;padding:20px}}
h1{{margin:0 0 6px;font-size:21px}}h2{{margin:20px 0 8px;font-size:16.5px;border-bottom:1px solid #e5e7eb;padding-bottom:4px}}
.lead{{background:#f8fafc;border-left:4px solid #1e3a5f;padding:10px 14px;border-radius:6px;font-size:13px;line-height:1.45;margin-bottom:12px}}
.howto{{background:#eff6ff;border:1px solid #bfdbfe;padding:9px 13px;border-radius:8px;font-size:12.5px;line-height:1.45;margin-bottom:14px}}
.kpis{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}}
.kpi{{background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #64748b;border-radius:8px;padding:8px 14px;min-width:140px;font-size:12px;cursor:pointer}}
.kpi b{{display:block;font-size:18px}}.kpi.done{{border-left-color:var(--done)}}.kpi.inprog{{border-left-color:var(--inprog)}}.kpi.planned{{border-left-color:var(--planned)}}.kpi.confirm{{border-left-color:var(--confirm)}}
.rm-list{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:10px;margin-bottom:14px}}
.rm-card{{border:1px solid #e2e8f0;border-left:4px solid #2563eb;border-radius:8px;padding:10px 12px;background:#fff;font-size:12.5px}}
.rm-card.ready_now{{border-left-color:var(--inprog)}}.rm-card.needs_confirm{{border-left-color:var(--confirm)}}.rm-card.blocked{{border-left-color:var(--blocked)}}
.rm-card b{{display:block;margin-bottom:4px;font-size:13px}}.rm-card .req{{color:#334155;font-size:12px}}.rm-card .unl{{color:#166534;font-size:11.5px;margin-top:4px}}
.cf-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:10px;margin-bottom:14px}}
.cf-card{{border:1px solid #fecaca;background:#fef2f2;border-radius:8px;padding:10px 12px;font-size:12.5px}}
.cf-card b{{display:block;margin-bottom:4px;color:#991b1b}}.cf-btns{{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}}
button{{font-size:12px;border:1px solid #cbd5e1;border-radius:6px;padding:5px 10px;background:#fff;cursor:pointer}}
button.primary,button.active{{background:#1e3a5f;color:#fff;border-color:#1e3a5f}}button.ok{{border-color:#15803d;color:#166534}}button.ok:hover{{background:#dcfce7}}
.tb{{display:flex;gap:7px;flex-wrap:wrap;align-items:center;margin-bottom:10px}}.toast{{font-size:12px;color:#15803d;font-weight:600}}
.gh,.row{{display:grid;grid-template-columns:420px 1fr;gap:12px;align-items:center}}
.gh{{border-bottom:2px solid #cbd5e1;padding:6px 0;font-size:11.5px;color:#475569;position:sticky;top:0;background:#fff;z-index:4}}
.axis{{position:relative;height:22px}}.tick{{position:absolute;top:0;font-size:10.5px;border-left:1px solid #cbd5e1;padding-left:4px;font-weight:600}}
.ph{{background:#e5e7eb;padding:6px 10px;font-weight:600;font-size:13px;margin-top:8px;border-radius:4px}}
.tw{{border-bottom:1px solid #e5e7eb}}.row{{padding:6px 4px;font-size:12px}}.row:hover{{background:#f8fafc}}
.lbl{{display:flex;gap:7px;align-items:flex-start}}.eb{{width:22px;height:22px;padding:0;line-height:18px;flex-shrink:0}}
.tag{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;color:#fff;margin-right:4px}}
.tag.done{{background:var(--done)}}.tag.in_progress{{background:var(--inprog)}}.tag.planned{{background:var(--planned)}}.tag.blocked{{background:var(--blocked)}}.tag.needs_confirm{{background:var(--confirm)}}
.tr{{position:relative;height:24px;background:#f8fafc;border-radius:4px;overflow:hidden}}
.bar{{position:absolute;top:4px;height:16px;border-radius:4px;min-width:7px}}
.bar.done{{background:var(--done)}}.bar.in_progress{{background:var(--inprog)}}.bar.planned{{background:var(--planned)}}.bar.blocked{{background:var(--blocked)}}.bar.needs_confirm{{background:var(--confirm)}}
.tl{{position:absolute;top:0;bottom:0;width:2px;background:#dc2626;z-index:2;pointer-events:none}}
.det{{background:#f8fafc;border-top:1px dashed #cbd5e1;padding:10px 14px 12px 32px;font-size:12.5px}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:8px}}@media(max-width:900px){{.cols{{grid-template-columns:1fr}}}}
.box{{background:#fff;border:1px solid #e2e8f0;border-radius:7px;padding:9px 12px}}.box h4{{margin:0 0 6px;font-size:12.5px}}.box ul{{margin:0;padding-left:16px;line-height:1.45}}
.box.ok h4{{color:#166534}}.box.todo h4{{color:#1e40af}}.prereq{{margin-top:6px;padding:6px 9px;background:#fff7ed;border-left:3px solid #d97706;border-radius:4px;font-size:12px}}
</style></head><body><div class="wrap">
<h1>{html.escape(plan['project_title'])}</h1>
<div class="lead" id="lead"></div>
<div class="howto">
  <b>Где и как подтверждать статусы (2 способа):</b><br>
  1) <b>В Obsidian (удобнее всего):</b> откройте <code>Мой дом.md</code>, поставьте галочку <code>[x]</code> напротив нужного ответа в блоке «Подтверждение спорных этапов» и выполните <code>python C:\\ObsidianSync\\bricks\\house_ai_synthesizer.py --sync-confirm</code>.<br>
  2) <b>Прямо здесь в браузере:</b> нажмите кнопку статуса на карточке ниже, затем нажмите <b>«Сохранить overrides JSON»</b>, положите скачанный файл в <code>C:\\ObsidianSync\\config\\house_gantt_overrides.json</code> и выполните <code>python C:\\ObsidianSync\\bricks\\house_ai_synthesizer.py --offline-render</code> (без расхода API).
</div>
<div class="kpis" id="kpis"></div>
<h2>1. Последовательность оставшихся этапов (что требуется сначала)</h2>
<div class="rm-list" id="roadmap"></div>
<h2>2. Требует вашего подтверждения (быстрые кнопки)</h2>
<div class="cf-grid" id="confirms"></div>
<div class="tb">
  <button class="primary" id="bDl">Сохранить overrides JSON</button>
  <button id="bCp">Копировать JSON</button>
  <button id="bRs">Сбросить несохраненные правки</button>
  <button id="bExp">Раскрыть все</button><button id="bCol">Свернуть</button>
  <span class="toast" id="toast"></span>
</div>
<h2>3. Диаграмма Ганта (2020 - 2027)</h2>
<div class="gh"><div>Этап строительства (деловое обобщение, нажмите ▸)</div><div class="axis" id="axis"></div></div>
<div id="rows"></div></div>
<script>
const plan={payload}, todayIso="{today_iso}";
let flt="all"; const exp=new Set(), mOv={{}};
const pIso=s=>{{if(!s)return null;const a=s.split("-");return new Date(+a[0],+a[1]-1,+a[2]);}};
const tDt=pIso(todayIso);
const stRu={{done:"Выполнено",in_progress:"В работе",planned:"План",blocked:"Заблокировано",needs_confirm:"Подтвердить",skip:"Исключено"}};
const rmRu={{ready_now:"Готово к старту",needs_confirm:"Нужно подтвердить",blocked:"Ожидает этапы",prepare:"Подготовить"}};
const toast=m=>{{const e=document.getElementById("toast");e.textContent=m;setTimeout(()=>e.textContent="",4000);}};
const effStages=()=>plan.stages.map(s=>mOv[s.stage_id]?Object.assign({{}},s,{{status:mOv[s.stage_id].status,status_override:true}}):s);
const mkOv=()=>{{const ov={{}};plan.stages.forEach(s=>{{if(mOv[s.stage_id])ov[s.stage_id]=mOv[s.stage_id];else if(s.status_override)ov[s.stage_id]={{status:s.status}};}});return JSON.stringify({{comment:"house_gantt.html v5",overrides:ov}},null,2);}};
const setSt=(id,st)=>{{mOv[id]={{status:st}};draw();toast("Обновлено! Нажмите «Сохранить overrides JSON» чтобы зафиксировать.");}};
function draw(){{
  document.getElementById("lead").textContent=`Обновлено: ${{plan.updated_at}} | Сегодня: {today_str} | ${{plan.overall_executive_summary}}`;
  const all=effStages().filter(s=>s.status!=="skip");
  const c=k=>all.filter(s=>s.status===k).length;
  document.getElementById("kpis").innerHTML=
    `<div class="kpi" data-f="all"><b>${{all.length}}</b><span>всего этапов</span></div>`+
    `<div class="kpi done" data-f="done"><b>${{c("done")}}</b><span>выполнено</span></div>`+
    `<div class="kpi inprog" data-f="in_progress"><b>${{c("in_progress")}}</b><span>в работе</span></div>`+
    `<div class="kpi planned" data-f="planned"><b>${{c("planned")}}</b><span>готово к запуску</span></div>`+
    `<div class="kpi" data-f="blocked"><b>${{c("blocked")}}</b><span>заблокировано</span></div>`+
    `<div class="kpi confirm" data-f="needs_confirm"><b>${{c("needs_confirm")}}</b><span>требуют подтверждения</span></div>`;
  document.querySelectorAll("#kpis .kpi").forEach(e=>e.onclick=()=>{{flt=e.dataset.f;draw();}});

  const rm=document.getElementById("roadmap"); rm.innerHTML="";
  const smap={{}}; effStages().forEach(s=>smap[s.stage_id]=s);
  const rmItems=(plan.execution_roadmap||[]).filter(r=>smap[r.stage_id]&&!["done","skip"].includes(smap[r.stage_id].status));
  if(!rmItems.length)rm.innerHTML="<div style='color:#15803d;font-size:13px'>Все этапы завершены!</div>";
  rmItems.forEach((r,idx)=>{{
    const stObj=smap[r.stage_id];
    const unmet=(stObj.depends_on||[]).filter(d=>smap[d]&&!["done","skip"].includes(smap[d].status)).map(d=>smap[d].title);
    const rd=stObj.status==="needs_confirm"?"needs_confirm":(unmet.length?"blocked":"ready_now");
    const card=document.createElement("div"); card.className="rm-card "+rd;
    card.innerHTML=`<b>${{idx+1}}. ${{r.stage_title}} <span class="tag ${{stObj.status}}">${{rmRu[rd]||rd}}</span></b>`+
      `<div class="req">${{unmet.length?("Требуется сначала: "+unmet.join(", ")):r.required_before_text}}</div>`+
      (r.next_step_unlocked?`<div class="unl">Далее открывает: ${{r.next_step_unlocked}}</div>`:"");
    rm.appendChild(card);
  }});

  const cf=document.getElementById("confirms"); cf.innerHTML="";
  const cfList=all.filter(s=>s.status==="needs_confirm");
  if(!cfList.length)cf.innerHTML="<div style='color:#15803d;font-size:13px'>Спорных этапов для подтверждения не осталось.</div>";
  cfList.forEach(s=>{{
    const d=document.createElement("div"); d.className="cf-card";
    d.innerHTML=`<b>${{s.title}}</b><div>${{s.confirm_question||s.executive_summary}}</div>`;
    const bt=document.createElement("div"); bt.className="cf-btns";
    [["done","✅ Выполнено","ok"],["in_progress","🔄 В работе",""],["planned","⏳ Не начато",""],["skip","🚫 Исключить",""]].forEach(([v,l,cls])=>{{
      const b=document.createElement("button"); b.textContent=l; if(cls)b.className=cls; b.onclick=()=>setSt(s.stage_id,v); bt.appendChild(b);
    }});
    d.appendChild(bt); cf.appendChild(d);
  }});

  const list=all.filter(s=>flt==="all"||s.status===flt);
  const minD=new Date(2020,0,1), maxD=new Date(2027,11,31), totD=Math.round((maxD-minD)/864e5)+1;
  const ax=document.getElementById("axis"); ax.innerHTML="";
  for(let y=2020;y<=2027;y++){{const p=(new Date(y,0,1)-minD)/864e5/totD*100;ax.insertAdjacentHTML("beforeend",`<div class="tick" style="left:${{p.toFixed(2)}}%">${{y}}</div>`);}}
  const tP=(tDt-minD)/864e5/totD*100;
  const root=document.getElementById("rows"); root.innerHTML=""; let cPh="";
  list.forEach(s=>{{
    if(s.phase!==cPh){{cPh=s.phase;const ph=document.createElement("div");ph.className="ph";ph.textContent=cPh;root.appendChild(ph);}}
    const tw=document.createElement("div"); tw.className="tw";
    const row=document.createElement("div"); row.className="row";
    const lbl=document.createElement("div"); lbl.className="lbl";
    const eb=document.createElement("button"); eb.className="eb"; eb.textContent=exp.has(s.stage_id)?"▾":"▸";
    eb.onclick=()=>{{exp.has(s.stage_id)?exp.delete(s.stage_id):exp.add(s.stage_id);draw();}};
    const bx=document.createElement("div");
    const tl=document.createElement("div"); tl.style.cssText="font-weight:600;cursor:pointer"; tl.textContent=s.title; tl.onclick=()=>eb.click();
    const sm=document.createElement("small"); sm.innerHTML=`<span class="tag ${{s.status}}">${{stRu[s.status]||s.status}}</span>${{s.start_date_str}} - ${{s.end_date_str}}`;
    bx.appendChild(tl); bx.appendChild(sm); lbl.appendChild(eb); lbl.appendChild(bx);
    const tr=document.createElement("div"); tr.className="tr"; tr.insertAdjacentHTML("beforeend",`<div class="tl" style="left:${{tP.toFixed(2)}}%"></div>`);
    const sd=pIso(s.start_iso), ed=pIso(s.end_iso);
    if(sd&&ed){{const cs=sd<minD?minD:sd,ce=ed>maxD?maxD:ed;if(ce>=minD){{const lp=Math.max(0,(cs-minD)/864e5/totD*100),wp=Math.max(.9,((ce-cs)/864e5+1)/totD*100);tr.insertAdjacentHTML("beforeend",`<div class="bar ${{s.status}}" style="left:${{lp.toFixed(2)}}%;width:${{Math.min(100-lp,wp).toFixed(2)}}%"></div>`);}}}}
    row.appendChild(lbl); row.appendChild(tr); tw.appendChild(row);
    if(exp.has(s.stage_id)){{
      const det=document.createElement("div"); det.className="det";
      const sum=document.createElement("div"); sum.innerHTML=`<b>Обобщение:</b> `; sum.appendChild(document.createTextNode(s.executive_summary)); det.appendChild(sum);
      const pr=document.createElement("div"); pr.className="prereq"; pr.innerHTML=`<b>Предварительные условия:</b> `; pr.appendChild(document.createTextNode(s.prerequisite_summary)); det.appendChild(pr);
      const bt=document.createElement("div"); bt.className="cf-btns";
      [["done","✅ Выполнено","ok"],["in_progress","🔄 В работе",""],["planned","⏳ План",""],["blocked","⏸ Заблокировано",""],["skip","🚫 Исключить",""]].forEach(([v,l,cls])=>{{const b=document.createElement("button");b.textContent=l;if(cls)b.className=cls;b.onclick=()=>setSt(s.stage_id,v);bt.appendChild(b);}});
      det.appendChild(bt);
      const cols=document.createElement("div"); cols.className="cols";
      const ok=document.createElement("div"); ok.className="box ok"; ok.innerHTML="<h4>✅ Выполнено (деловое резюме)</h4><ul>"+(s.completed_items&&s.completed_items.length?s.completed_items.map(x=>`<li>${{x.replace(/</g,"&lt;")}}</li>`).join(""):"<li style='color:#64748b'>завершенных работ пока не зафиксировано</li>")+"</ul>";
      const td=document.createElement("div"); td.className="box todo"; td.innerHTML="<h4>☐ Предстоит выполнить</h4><ul>"+(s.remaining_items&&s.remaining_items.length?s.remaining_items.map(x=>`<li>${{x.replace(/</g,"&lt;")}}</li>`).join(""):"<li style='color:#15803d'>открытых работ не осталось</li>")+"</ul>";
      cols.appendChild(ok); cols.appendChild(td); det.appendChild(cols); tw.appendChild(det);
    }}
    root.appendChild(tw);
  }});
}}
document.getElementById("bExp").onclick=()=>{{plan.stages.forEach(s=>exp.add(s.stage_id));draw();}};
document.getElementById("bCol").onclick=()=>{{exp.clear();draw();}};
document.getElementById("bDl").onclick=()=>{{const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([mkOv()],{{type:"application/json;charset=utf-8"}}));a.download="house_gantt_overrides.json";a.click();toast("Скачано - замените C:\\\\ObsidianSync\\\\config\\\\house_gantt_overrides.json");}};
document.getElementById("bCp").onclick=async()=>{{try{{await navigator.clipboard.writeText(mkOv());toast("JSON скопирован");}}catch(e){{toast("Используйте кнопку скачивания");}}}};
document.getElementById("bRs").onclick=()=>{{Object.keys(mOv).forEach(k=>delete mOv[k]);draw();toast("Правки сброшены");}};
draw();
</script></body></html>"""


def _export_xlsx(plan: dict, out_path: Path) -> bool:
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return False
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = "Дорожная карта и Гант"
    hf, hfn = PatternFill("solid", fgColor="1E3A5F"), Font(bold=True, color="FFFFFF")
    h1 = ["Фаза", "ID", "Этап", "Статус", "Начало", "Окончание", "Обобщение", "Условия старта (зависимости)", "Выполнено", "Требуется выполнить"]
    ws.append(h1)
    for col in range(1, len(h1) + 1):
        c = ws.cell(1, col); c.fill = hf; c.font = hfn; c.alignment = Alignment(horizontal="center")
    for s in plan["stages"]:
        if s["status"] == "skip":
            continue
        ws.append([s["phase"], s["stage_id"], s["title"], s["status"], s["start_date_str"], s["end_date_str"], s["executive_summary"], s["prerequisite_summary"], "\n".join(s.get("completed_items") or []), "\n".join(s.get("remaining_items") or [])])
        for col in (7, 8, 9, 10):
            ws.cell(ws.max_row, col).alignment = Alignment(wrap_text=True, vertical="top")
    for i, w in enumerate((28, 18, 30, 14, 12, 12, 42, 38, 42, 42), 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    ws2 = wb.create_sheet("Последовательность работ")
    h2 = ["Шаг", "Этап", "Готовность", "Что требуется ДО", "Что открывает далее"]
    ws2.append(h2)
    for col in range(1, len(h2) + 1):
        c = ws2.cell(1, col); c.fill = hf; c.font = hfn; c.alignment = Alignment(horizontal="center")
    for r in plan["execution_roadmap"]:
        ws2.append([r["step_order"], r["stage_title"], r["readiness"], r["required_before_text"], r["next_step_unlocked"]])
    for i, w in enumerate((8, 34, 16, 54, 38), 1):
        ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws2.freeze_panes = "A2"
    out_path.parent.mkdir(parents=True, exist_ok=True); wb.save(str(out_path))
    return True


def _upsert_hub(hub: Path, block_md: str) -> bool:
    raw = hub.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)
    nb = re.sub(rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}", lambda _: block_md.strip(), body, count=1) if (GANTT_START in body and GANTT_END in body) else ((body.rstrip() + "\n\n---\n\n" + block_md.strip() + "\n") if body.strip() else (block_md.strip() + "\n"))
    nr = (fm + nb) if fm else nb
    if nr == raw:
        return False
    backup_file(hub, tag="house_ai_gantt"); atomic_write_text(hub, nr)
    return True


def _render_all_outputs(plan: dict, hub: Path | None, apply_note: bool) -> dict:
    md = render_markdown_report(plan)
    ht = render_html(plan, date.today())
    atomic_write_text(REPORT_MD_PATH, md)
    atomic_write_text(REPORT_HTML_PATH, ht)
    x_ok = _export_xlsx(plan, REPORT_XLSX_PATH)
    upd = _upsert_hub(hub, md) if (apply_note and hub and hub.exists()) else False
    return {"xlsx": x_ok, "hub_updated": upd, "md": md}


def run_selftest() -> None:
    assert PREFILTER_NOISE_RE.search("Разборы Гребенюка: Девушка зарабатывает 5 млн. руб. в год на воротах")
    assert PREFILTER_NOISE_RE.search("доложить данные по ДТП, в результате которого были повреждены ворота")
    assert PREFILTER_NOISE_RE.search("Успел переодеться и приехала Катерина")
    assert not PREFILTER_NOISE_RE.search("Нужно докупить 5 секций и 4 столба на забор у Белобородова")
    assert not PREFILTER_NOISE_RE.search("Газификация дома: требуется установка окон и дверей и подготовка котельной")

    mock_plan = {
        "project_title": "Тестовый дом",
        "overall_executive_summary": "Тест",
        "stages": [
            {"stage_id": "windows_doors", "phase": "4. Контур", "title": "Окна и двери", "executive_summary": "Нужно закрыть контур", "status": "needs_confirm", "priority": "needs_confirm", "start_date_str": "01.10.2026", "end_date_str": "15.10.2026", "depends_on": [], "prerequisite_summary": "коробка готова", "completed_items": [], "remaining_items": ["установить окна"], "confirm_question": "Установлены ли окна?"},
            {"stage_id": "well_water", "phase": "5. Инженерия", "title": "Подготовка скважины", "executive_summary": "Нужна вода", "status": "planned", "priority": "ready_now", "start_date_str": "01.11.2026", "end_date_str": "15.11.2026", "depends_on": [], "prerequisite_summary": "блокеров нет", "completed_items": [], "remaining_items": ["обустройство"], "confirm_question": ""},
            {"stage_id": "gasification", "phase": "5. Инженерия", "title": "Газификация", "executive_summary": "Подводка газа", "status": "planned", "priority": "ready_now", "start_date_str": "01.12.2026", "end_date_str": "20.12.2026", "depends_on": ["windows_doors", "well_water"], "prerequisite_summary": "", "completed_items": [], "remaining_items": ["врезка"], "confirm_question": ""},
            {"stage_id": "landscaping", "phase": "7. Участок", "title": "Выравнивание участка", "executive_summary": "Сделано", "status": "done", "priority": "done", "start_date_str": "01.04.2027", "end_date_str": "10.04.2027", "depends_on": [], "prerequisite_summary": "готово", "completed_items": ["укатка"], "remaining_items": [], "confirm_question": ""},
        ],
        "execution_roadmap": [{"step_order": 1, "stage_id": "gasification", "stage_title": "Газификация", "readiness": "blocked", "required_before_text": "", "next_step_unlocked": "пуск отопления"}],
    }
    res1 = sanitize_and_apply_overrides(mock_plan, {"overrides": {}}, today=date(2026, 12, 17))
    sm1 = {s["stage_id"]: s for s in res1["stages"]}
    assert sm1["landscaping"]["end_iso"] <= "2026-12-17", "Done task leaked into 2027!"
    assert sm1["gasification"]["status"] == "blocked" and "Окна и двери" in sm1["gasification"]["prerequisite_summary"]

    res2 = sanitize_and_apply_overrides(mock_plan, {"overrides": {"windows_doors": {"status": "done"}, "well_water": {"status": "done"}}}, today=date(2026, 12, 17))
    sm2 = {s["stage_id"]: s for s in res2["stages"]}
    assert sm2["gasification"]["status"] == "planned" and sm2["gasification"]["priority"] == "ready_now"

    md = render_markdown_report(res1)
    assert "[stage:windows_doors=done]" in md and "Газификация" in md
    ht = render_html(res1, date(2026, 12, 17))
    assert "{{" not in ht and "const plan={" in ht and "Где и как подтверждать" in ht
    print("[SELFTEST house_ai_synthesizer v5] PASS (фильтр, анти-2027, зависимости, Obsidian-подтверждение, HTML/MD OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="ИИ-аналитик мастер-плана, зависимостей и диаграммы Ганта дома (v5)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--apply", action="store_true", help="Встроить отчет и чекбоксы подтверждения в Мой дом.md")
    ap.add_argument("--sync-confirm", action="store_true", help="Считать [x] из Мой дом.md и пересчитать без API")
    ap.add_argument("--offline-render", action="store_true", help="Пересчитать HTML/MD/XLSX из сохраненного плана и overrides без API")
    ap.add_argument("--reset-cache", action="store_true", help="Сбросить кэш ИИ-извлечения")
    args = ap.parse_args()

    if args.selftest:
        run_selftest(); return

    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        hub = vindex.find_note("Мой дом")
        hub = hub if (hub and hub.exists()) else None

        if args.sync_confirm or args.offline_render:
            synced = sync_confirmations_from_obsidian(cfg, vindex) if args.sync_confirm else 0
            raw_plan = _load_json(PLAN_JSON_PATH, {})
            if not raw_plan.get("stages"):
                raise RuntimeError(f"Файл {PLAN_JSON_PATH} пуст. Сначала запустите скрипт без флага --offline-render.")
            overrides = _load_json(OVERRIDES_PATH, {"overrides": {}})
            clean_plan = sanitize_and_apply_overrides(raw_plan, overrides, date.today())
            _save_json(PLAN_JSON_PATH, clean_plan)
            out = _render_all_outputs(clean_plan, hub, apply_note=(args.apply or args.sync_confirm))
            print(f"[HOUSE_AI] Пересчет без API завершен (считано [x] из Obsidian: {synced}, обновлен Мой дом.md: {out['hub_updated']}).", flush=True)
            print(f"[HOUSE_AI] HTML: {REPORT_HTML_PATH} | MD: {REPORT_MD_PATH}", flush=True)
            return

        sync_confirmations_from_obsidian(cfg, vindex)
        excerpts, sources, hub = collect_house_excerpts(cfg, vindex)
        print(f"[HOUSE_AI] Найдено профильных заметок: {len(sources)}, дат/блоков для ИИ-анализа: {len(excerpts)}.", flush=True)

        gemini = create_gemini_client(cfg, timeout_ms=AI_TIMEOUT_MS)
        facts = _pass1_extract_facts_ai(gemini, cfg, excerpts, reset_cache=args.reset_cache)
        if not facts:
            raise RuntimeError("ИИ не вернул строительных фактов. Проверьте содержимое заметок дома и ключ GEMINI_API_KEY.")

        overrides = _load_json(OVERRIDES_PATH, {"overrides": {}})
        raw_plan = _pass2_synthesize_master_plan(gemini, cfg, facts, overrides)
        clean_plan = sanitize_and_apply_overrides(raw_plan, overrides, date.today())
        _save_json(PLAN_JSON_PATH, clean_plan)
        out = _render_all_outputs(clean_plan, hub, apply_note=args.apply)

        print(f"[HOUSE_AI v5] ГОТОВО! Этапов: {len(clean_plan['stages'])}, шагов дорожной карты: {len(clean_plan['execution_roadmap'])}.", flush=True)
        print(f"[HOUSE_AI v5] Встроено в Мой дом.md: {out['hub_updated']} | XLSX: {REPORT_XLSX_PATH if out['xlsx'] else 'нет openpyxl'}", flush=True)
        print(f"[HOUSE_AI v5] HTML: {REPORT_HTML_PATH}", flush=True)
        print(f"[HOUSE_AI v5] MD: {REPORT_MD_PATH}", flush=True)


if __name__ == "__main__":
    main()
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

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    FENCE, WIKILINK_RE, FullVaultIndex, atomic_write_text,
    backup_file, load_config, log, norm_dedup_key, parse_note_date, split_frontmatter,
)

TEMPLATE_PATH = BASE_DIR / "config" / "house_gantt_template.json"
OVERRIDES_PATH = BASE_DIR / "config" / "house_gantt_overrides.json"
REPORT_MD_PATH = BASE_DIR / "handoff" / "house_gantt_report.md"
EVIDENCE_MD_PATH = BASE_DIR / "handoff" / "house_gantt_evidence.md"
REPORT_HTML_PATH = BASE_DIR / "handoff" / "house_gantt.html"
REPORT_XLSX_PATH = BASE_DIR / "handoff" / "house_gantt.xlsx"
LOCK_PATH = BASE_DIR / "handoff" / ".house_gantt.lock"
GANTT_START, GANTT_END = "<!-- HOUSE_GANTT_START -->", "<!-- HOUSE_GANTT_END -->"

DATE_LINE_START_RE = re.compile(
    r"^\s*(?:[-*–•]\s*)?(?:\[\[(?:[^\]|]*/)?(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]+)?\]\]|(?<!\d)(\d{2}\.\d{2}\.\d{4})(?!\d))"
)
CHECKBOX_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s+\[([ xX/\-])\]\s*(.+)$")
BULLET_RE = re.compile(r"^\s*(?:[-*–•]|\d+\.)\s+(.+)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
CALENDAR_STEM_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$|^(?:неделя с |план на |анализ неделя)", re.I)
PURE_LINK_LINE_RE = re.compile(r"^\s*\[\[[^\]]+\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
MONTH_YEAR_RE = re.compile(
    r"^(?:20\d{2}|январ\w*|феврал\w*|март\w*|апрел\w*|ма[йя]|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)$",
    re.I,
)
REPORT_ECHO_RE = re.compile(
    r"^(?:\*\*\d+\.\s|этап работы\b|описание:|материалы и инструмент:|критерий готовности:|типовые шаги:|операции из файлов|протокол доказательств|сводный алгоритм|детализированный план|диаграмма ганта)",
    re.I,
)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\s*;\s+|\n+")

# Фильтр личных мыслей, быта, одежды, еды, поездок и инвентарных описаний
PERSONAL_NOISE_RE = re.compile(
    r"\b(?:выехал\w*|приехал\w*|доехал\w*|вернул\w*|поехал\w*|еду\s+в|в\s+районе\s+\d{1,2}:\d{2}|"
    r"переодел\w*|переодеть\w*|надел\w*|снял\w*\s+(?:сапог|ботин|куртк)|сапог\w*|ботинк\w*|куртк\w*|шапк\w*|перчатк\w*|одежд\w*|"
    r"тепло\s+и\s+комфортно|комфортно\s+работать|удобно\s+тоже\s+было|нога\s+уверенно|тепло\s+ходить|по\s+снегу|"
    r"позаимствовал\w*|одолжил\w*|наелся\w*|поел\w*|перекусил\w*|обедал\w*|ужинал\w*|завтракал\w*|тяжело\s+дышать|"
    r"чай\b|кофе\b|устал\w*|ложусь\s+спать|сон\b|снилось|настроен\w*|время\s+покажет|кажется,?\s+надежнее|"
    r"была\s+очень\s+крутая|были\s+очень\s+тяжелые|решил,?\s+что\s+не\s+буду|их\s+у\s+меня\s+\d+|"
    r"можно\s+будет\s+использовать|теперь\s+можно\s+выносить|в\s+последующем|одна\s+винтом|вторая\s*-\s*на|"
    r"вспомнил\w*|задумал\w*|осознаю|нравится\s+мне|поговорил\w*|поболтал\w*|посидел\w*|"
    r"приехал[аи]?\s+[А-ЯЁ][а-яё]+|пришел\w*\s+[А-ЯЁ][а-яё]+|работал[аи]?\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+со\s+своим|"
    r"со\s+своим\s+помощником|сегодня\s+погода|погода\s+была|замерз\w*|промок\w*|мозол\w*|спина\s+болит|"
    r"договорил\w*\s+о\s+встреч|помогать\s+[А-ЯЁ][а-яё]+|помог\w*\s+[А-ЯЁ][а-яё]+|у\s+сосед\w*|в\s+банке\b|суд\w*)\b",
    re.I,
)
INVENTORY_ONLY_RE = re.compile(
    r"^\s*(?:доски?|брус|бревн\w*|саморезы|гвозди|лиственниц\w*)\s+[^.]*\b\d+\s*(?:шт\.?|м3|куб|м2|кв\.?\s*м)\b",
    re.I,
)
LEADING_FILLER_RE = re.compile(
    r"^(?:также|потом|далее|затем|сегодня|вчера|позавчера|кроме\s+того,?|в\s+итоге,?|после\s+этого,?|одновременно,?|"
    r"у\s+них\s+в\s+самом\s+разгаре\s+работа\s+по|в\s+самом\s+разгаре\s+работа\s+по|работа\s+по|занимался\s+тем,?\s+что|"
    r"вечером|утром|днем|на\s+участке|в\s+тарасково|приступил\s+к)\s+",
    re.I,
)

WORK_VERB_RE = re.compile(
    r"\b(?:выполн\w*|законч\w*|заверш\w*|сделал\w*|сделан\w*|доделал\w*|доделан\w*|переделал\w*|переделан\w*|"
    r"постро\w*|залил\w*|залит\w*|забетонир\w*|смонтир\w*|монтаж\w*|установ\w*|обработ\w*|покрас\w*|покрашен\w*|"
    r"прогрунт\w*|отшлиф\w*|шлифов\w*|зачист\w*|полож\w*|улож\w*|укладыв\w*|постел\w*|застел\w*|настил\w*|покрыл\w*|покрыт\w*|"
    r"нанес\w*|промаз\w*|пропит\w*|подключ\w*|провел\w*|пролож\w*|подвел\w*|завел\w*|утепл\w*|обшил\w*|обшит\w*|"
    r"зашил\w*|зашит\w*|подшил\w*|подшит\w*|накрыл\w*|постав\w*|повес\w*|закреп\w*|прикрут\w*|закрут\w*|вкрут\w*|"
    r"прибил\w*|просверл\w*|врез\w*|вырез\w*|выпил\w*|распил\w*|подрез\w*|накле\w*|прикле\w*|скле\w*|прокле\w*|"
    r"запен\w*|пропен\w*|выровн\w*|выравн\w*|отсып\w*|засып\w*|утрамб\w*|раскат\w*|откач\w*|выкоп\w*|вырыл\w*|"
    r"прокоп\w*|копк\w*|расчист\w*|размет\w*|натянул\w*|собрал\w*|собран\w*|сборк\w*|сварил\w*|привар\w*|затянул\w*|"
    r"отремонт\w*|починил\w*|замен\w*|закуп\w*|купил\w*|выкуп\w*|заказ\w*|оплат\w*|привез\w*|завез\w*|достав\w*|"
    r"конопат\w*|герметиз\w*|фрезер\w*|антисепт\w*|армир\w*|бетонир\w*|вязал\w*\s+арматур|обрешет\w*|запуст\w*|опресс\w*|готов[аоы]?)\b",
    re.I,
)
DONE_VERB_RE = re.compile(
    r"\b(?:выполн\w*|законч\w*|заверш\w*|сделал\w*|сделан\w*|доделал\w*|доделан\w*|переделал\w*|переделан\w*|"
    r"постро\w*|залил\w*|залит\w*|забетонир\w*|смонтир\w*|установ\w*|обработ\w*|покрас\w*|покрашен\w*|"
    r"прогрунт\w*|отшлиф\w*|зачист\w*|полож\w*|улож\w*|укладывал\w*|постел\w*|застел\w*|покрыл\w*|покрыт\w*|"
    r"нанес\w*|промаз\w*|пропит\w*|подключ\w*|провел\w*|пролож\w*|подвел\w*|завел\w*|утепл\w*|обшил\w*|обшит\w*|"
    r"зашил\w*|зашит\w*|подшил\w*|подшит\w*|накрыл\w*|постав\w*|повес\w*|закреп\w*|прикрут\w*|закрут\w*|вкрут\w*|"
    r"прибил\w*|просверл\w*|врез\w*|вырез\w*|выпил\w*|распил\w*|подрез\w*|накле\w*|прикле\w*|скле\w*|прокле\w*|"
    r"запен\w*|пропен\w*|выровн\w*|выравн\w*|отсып\w*|засып\w*|утрамб\w*|раскат\w*|откач\w*|выкоп\w*|вырыл\w*|"
    r"прокоп\w*|расчист\w*|размет\w*|натянул\w*|собрал\w*|собран\w*|сварил\w*|привар\w*|затянул\w*|"
    r"отремонт\w*|починил\w*|замен\w*|закуп\w*|купил\w*|выкуп\w*|заказ\w*|оплат\w*|привез\w*|завез\w*|достав\w*|"
    r"готово|готов[аы]?)\b",
    re.I,
)
PREP_ACTION_RE = re.compile(r"\b(?:купил\w*|выкуп\w*|закуп\w*|заказ\w*|забрал\w*|привез\w*|завез\w*|достав\w*|оплат\w*)\b", re.I)
OPEN_PLAN_RE = re.compile(r"\b(?:нужно|надо|требуется|необходимо|планирую|предстоит|осталось|доделать|доработать|исправить|устранить|заказать|купить|закупить)\b", re.I)
ACTIVE_RE = re.compile(r"\b(?:начал\w*|приступил\w*|делаю|продолжаю|в\s+процессе|собираю|шлифую|крашу|монтирую|укладываю|копаю|строю|сборк\w*)\b", re.I)
URGENT_RE = re.compile(r"\b(?:срочн\w*|незамедлительн\w*|критичн\w*|протечк\w*|течет|гниет|авари\w*|провали\w*|опасн\w*)\b", re.I)

HOUSE_DIARY_RE = re.compile(
    r"\b(?:мой дом|моего дома|сруб\w*|тарас\w*|шкант\w*|нагел\w*|джут\w*|фундамент\w*|подвал\w*|стропил\w*|обрешетк\w*|"
    r"кровл\w*|террас\w*|веранд\w*|ворот[аы]\b|обсад\w*|окосячк\w*|конопатк\w*|теплый шов|шлифовк\w*|rubio|monocoat|"
    r"торц\w*\s+(?:бр|сруб)|фрезер\w*|циркуляр\w*|клей\s+titan|чистов\w*\s+пол|чернов\w*\s+пол|лаг\w*\s+пол|усадк\w*|"
    r"септик\w*|крыш\w*\s+(?:дом|навес|террас|веранд)|направляющ\w*\s+для\s+фрезера|каток\w*\s+участ)\b",
    re.I,
)
SKIP_SECTIONS = ("уведомления обработки", "сводка изменений", "исчерпывающий ответ")
SKIP_STEMS = {
    "машин", "автосервис", "обслуживание машины", "требуется сделать в машине", "бенз", "савчука",
    "коммунальные платежи", "фссп", "исполнительные производства", "финансовый учет", "пзго",
    "архитектор", "системные инструкции lego", "контроль и отложенные задачи", "зарплата на пзго",
    "мои правовые и судебные дела",
}
SKIP_PARTS = ("харада", "парол", "аккаунт", "дневник", "шаблон", "промпт")
STEM_TO_TASK = {
    "пол": "i2_floor_finish", "зал": "i4_hall", "направляющая для фрезера": "i4_hall",
    "сруб": "s3_walls", "подвал": "f1_excavation", "терраса": "x1_terrace", "веранда": "x1_terrace", "ворота": "x2_gates",
}
STOP_WORDS = {
    "для", "над", "под", "при", "про", "без", "или", "как", "так", "что", "это", "все", "еще", "уже",
    "дома", "дом", "работы", "работа", "этап", "этапа", "часть", "участке", "участок", "очень", "свой",
    "свои", "одной", "вход", "входа",
}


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


_fmt_d = lambda d: d.strftime("%d.%m.%Y") if d else "без даты"
_fmt_iso = lambda d: d.strftime("%Y-%m-%d")
_indent_len = lambda ln: len(ln.expandtabs(4)) - len(ln.expandtabs(4).lstrip(" "))


def _clean_mmd(text: str, max_len: int = 50) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "")
    s = re.sub(r"\s+", " ", s.replace(":", " -").replace(";", ",").replace("#", "").replace("`", "").replace('"', "'")).strip()
    return (s[: max_len - 3].rstrip() + "...") if len(s) > max_len else s


def _stems(text: str) -> set[str]:
    words = re.sub(r"[^a-zа-яё0-9]+", " ", (text or "").lower()).split()
    return {w[:5] for w in words if len(w) >= 4 and w not in STOP_WORDS}


def _strip_gantt_block(body: str) -> str:
    return re.sub(rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}", "", body or "")


def _clean_clause(text: str) -> str:
    s = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text or "").strip()
    s = re.sub(r"^\s*(?:[-*–•]|\d+\.)\s*(?:\[[ xX/\-]\]\s*)?", "", s).strip()
    s = re.sub(r"^\[\d{2}\.\d{2}\.\d{4}\]\s*", "", s).strip()
    s = re.sub(r"^\d{2}\.\d{2}\.\d{4}\s*[-–:]?\s*", "", s).strip()
    for _ in range(3):
        ns = LEADING_FILLER_RE.sub("", s).strip()
        if ns == s:
            break
        s = ns
    s = re.sub(r"\s+", " ", s).strip(" .!;,:-–")
    dative_map = (
        ("сборке ", "сборка "), ("укладке ", "укладка "), ("монтажу ", "монтаж "),
        ("покраске ", "покраска "), ("заливке ", "заливка "), ("устройству ", "устройство "),
        ("установке ", "установка "), ("обработке ", "обработка "), ("шлифовке ", "шлифовка "),
        ("утеплению ", "утепление "), ("подшивке ", "подшивка "), ("отделке ", "отделка "),
    )
    low_s = s.lower()
    for pref, repl in dative_map:
        if low_s.startswith(pref):
            s = repl + s[len(pref):]
            break
    if s and s[0].isupper() and not s[:2].isupper():
        s = s[0].lower() + s[1:]
    return s


def _distill_clauses(raw_line: str, is_diary: bool, task_rxs: list[re.Pattern] | None = None) -> list[dict]:
    cb = CHECKBOX_RE.match(raw_line)
    if cb:
        mark = cb.group(1).lower()
        st = {"x": "done", "/": "active", "-": "skip"}.get(mark, "planned")
        cleaned = _clean_clause(cb.group(2))
        if len(cleaned) < 5 or REPORT_ECHO_RE.match(cleaned) or PERSONAL_NOISE_RE.search(cleaned):
            return []
        if len(cleaned) > 125:
            cleaned = cleaned[:122].rsplit(" ", 1)[0] + "..."
        return [{"text": cleaned, "status": st, "is_cb": True, "is_prep": bool(PREP_ACTION_RE.search(cleaned)), "is_urgent": bool(URGENT_RE.search(cleaned))}]

    plain_line = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), raw_line).strip()
    if REPORT_ECHO_RE.match(plain_line.lstrip("-*–• ")) or INVENTORY_ONLY_RE.match(plain_line):
        return []

    out = []
    for part in SENTENCE_SPLIT_RE.split(plain_line):
        cand = _clean_clause(part)
        if len(cand) < 7 or len(cand) > 135:
            continue
        if MONTH_YEAR_RE.match(cand) or REPORT_ECHO_RE.match(cand) or INVENTORY_ONLY_RE.match(cand):
            continue
        if PERSONAL_NOISE_RE.search(cand):
            continue
        if is_diary and not HOUSE_DIARY_RE.search(cand):
            continue
        has_work = bool(WORK_VERB_RE.search(cand))
        has_plan = bool(OPEN_PLAN_RE.search(cand))
        if not has_work and not has_plan:
            continue
        if task_rxs is not None and not any(rx.search(cand) for rx in task_rxs):
            continue

        if ACTIVE_RE.search(cand):
            st = "active"
        elif DONE_VERB_RE.search(cand) and not has_plan:
            st = "done"
        elif has_plan and not DONE_VERB_RE.search(cand):
            st = "planned"
        elif DONE_VERB_RE.search(cand) and has_plan:
            st = "active"
        else:
            st = "planned" if "план" in cand else "done"
        out.append({
            "text": cand, "status": st, "is_cb": False,
            "is_prep": bool(PREP_ACTION_RE.search(cand)), "is_urgent": bool(URGENT_RE.search(cand)),
        })
    return out


def _load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        d = json.loads(path.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else default
    except (OSError, json.JSONDecodeError, ValueError):
        return default


def _is_house_note(p: Path | None) -> bool:
    if not p or not p.exists() or not p.is_file():
        return False
    low = p.stem.strip().lower()
    return low not in SKIP_STEMS and not CALENDAR_STEM_RE.search(p.stem) and not any(k in low for k in SKIP_PARTS)


def _discover_bfs(vindex: FullVaultIndex, max_depth: int = 3) -> tuple[Path | None, list[Path]]:
    hub = vindex.find_note("Мой дом")
    hub = hub if (hub and hub.exists()) else None
    notes, seen, q = [], set(), deque()

    def push(p: Path | None, d: int) -> None:
        if _is_house_note(p) and p.resolve() not in seen:
            seen.add(p.resolve()); notes.append(p)
            if d < max_depth:
                q.append((p, d))

    push(hub, 0)
    for st in ("пол", "зал", "Сруб", "Тарасково", "Направляющая для фрезера", "подвал", "Терраса", "Веранда", "Ворота"):
        push(vindex.find_note(st), 1)
    name_rx = re.compile(r"пол|зал|дом|доск|клей|фрезер|крыш|окн|двер|участ|сруб|террас|веранд|ворот|подвал|бань|лестн|потолок|плинтус|наличн|утепл|септик|отопл", re.I)
    while q and len(notes) < 120:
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
                if depth >= 1 and not ("мой дом" in str(cand).lower() or "дом" in cand.parent.name.lower() or HOUSE_DIARY_RE.search(cand.stem) or name_rx.search(cand.stem)):
                    continue
                push(cand, depth + 1)
                if len(notes) >= 120:
                    return hub, notes
    return hub, notes


def _collect_facts(cfg, vindex: FullVaultIndex, tmpl: dict) -> tuple[list[dict], list[Path], Path | None, int]:
    today = date.today()
    min_dt = parse_note_date(str(tmpl.get("min_project_date") or ""), cfg.date_format) or date(2020, 1, 1)
    excludes = [re.compile(x, re.I) for x in (tmpl.get("base_exclude") or [])]
    hub, sources = _discover_bfs(vindex, max_depth=3)
    facts, dropped = [], 0

    def scan(p: Path, def_day: date | None, is_diary: bool) -> None:
        nonlocal dropped
        try:
            raw_body = split_frontmatter(p.read_text(encoding="utf-8-sig", errors="ignore"))[1]
            body = _strip_gantt_block(raw_body)
        except OSError:
            return
        in_f, skip_s, act_dt, sec = False, False, def_day, ""
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_f = not in_f; continue
            if in_f:
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                sec = hm.group(2).strip(); skip_s = any(k in sec.lower() for k in SKIP_SECTIONS); continue
            if skip_s or not ln.strip() or PURE_LINK_LINE_RE.match(ln):
                continue
            ind = _indent_len(ln)
            if not is_diary:
                dm = DATE_LINE_START_RE.match(ln)
                if dm:
                    pd = parse_note_date(dm.group(1) or dm.group(2), cfg.date_format)
                    if pd and min_dt <= pd <= today:
                        act_dt = pd
                    else:
                        if pd and pd < min_dt:
                            dropped += 1
                        act_dt = None
                elif ind == 0 and not CHECKBOX_RE.match(ln) and not BULLET_RE.match(ln):
                    act_dt = None
            if act_dt and (act_dt > today or act_dt < min_dt):
                dropped += 1; continue
            if any(rx.search(ln) for rx in excludes):
                continue
            for item in _distill_clauses(ln, is_diary=is_diary):
                eff_st = item["status"]
                if eff_st == "active" and not item["is_cb"] and act_dt and (today - act_dt).days > 120:
                    eff_st = "done"
                facts.append({
                    "date": act_dt, "source": p.stem, "section": sec, "is_diary": is_diary,
                    "text": item["text"], "status": eff_st, "is_cb": item["is_cb"],
                    "is_prep": item["is_prep"], "is_urgent": item["is_urgent"],
                })

    for np in sources:
        scan(np, None, False)
    for day, mdp in sorted(vindex.dated_notes.items()):
        if min_dt <= day <= today:
            scan(mdp, day, True)
    return facts, sources, hub, dropped


def _cluster_facts(facts: list[dict], tid: str, sub_ov: dict) -> list[dict]:
    rank = {"done": 4, "skip": 3, "active": 2, "planned": 1}
    clusters: list[dict] = []
    for f in sorted(facts, key=lambda x: x["date"] or date.min):
        dk, st_set = norm_dedup_key(f["text"]), _stems(f["text"])
        if not dk:
            continue
        hit = None
        for idx, c in enumerate(clusters):
            if dk == c["_dk"] or (len(dk) >= 16 and (dk in c["_dk"] or c["_dk"] in dk)):
                hit = idx; break
            if st_set and c["_st"]:
                inter = len(st_set & c["_st"])
                if inter >= 2 and inter / max(1, min(len(st_set), len(c["_st"]))) >= 0.68:
                    hit = idx; break
        if hit is None:
            sid = f"{tid}__op_{hashlib.sha1(dk[:100].encode('utf-8')).hexdigest()[:8]}"
            ov_st = str((sub_ov.get(sid) or {}).get("status") or "").strip().lower()
            has_ov = ov_st in ("done", "active", "planned", "skip")
            clusters.append({
                "op_id": sid, "text": f["text"], "status": ov_st if has_ov else f["status"],
                "st_src": "overrides" if has_ov else ("чекбокс" if f["is_cb"] else "факт"),
                "first_date": f["date"], "last_date": f["date"], "count": 1,
                "sources": [f["source"]], "is_cb": f["is_cb"],
                "is_prep": f["is_prep"], "is_urgent": f["is_urgent"], "_dk": dk, "_st": st_set,
            })
        else:
            c = clusters[hit]
            c["count"] += 1
            if f["source"] not in c["sources"]:
                c["sources"].append(f["source"])
            if f["date"]:
                if not c["first_date"] or f["date"] < c["first_date"]:
                    c["first_date"] = f["date"]
                if not c["last_date"] or f["date"] > c["last_date"]:
                    c["last_date"] = f["date"]
            if c["st_src"] != "overrides":
                if f["is_cb"] and not c["is_cb"]:
                    c["status"], c["is_cb"], c["st_src"] = f["status"], True, "чекбокс"
                elif rank.get(f["status"], 0) > rank.get(c["status"], 0):
                    c["status"] = f["status"]
            if f["is_urgent"]:
                c["is_urgent"] = True
            if f["is_prep"]:
                c["is_prep"] = True

    for c in clusters:
        c.pop("_dk", None); c.pop("_st", None)
    clusters.sort(key=lambda x: (0 if x["status"] != "done" else 1, x["first_date"] or date.max, -x["count"]))
    return clusters


def _match_facts_to_tasks(facts: list[dict], tasks: list[dict]) -> dict[str, list[dict]]:
    comp = [(t, [re.compile(kw, re.I) for kw in (t.get("keywords") or [])]) for t in tasks]
    by_t: dict[str, list[dict]] = defaultdict(list)
    for f in facts:
        hint = STEM_TO_TASK.get(f["source"].strip().lower())
        best_id, best_sc = None, 0
        for t, rxs in comp:
            sc = sum(10 + min(15, len(rx.pattern)) for rx in rxs if rx.search(f["text"]))
            if hint == t["id"] and sc == 0 and not f["is_diary"]:
                sc = 8
            if sc > best_sc:
                best_sc, best_id = sc, t["id"]
        if best_id and best_sc >= 8:
            by_t[best_id].append(f)
    return by_t


def _fmt_span(d1: date | None, d2: date | None) -> str:
    if not d1 and not d2:
        return ""
    if d1 and d2 and d1 != d2:
        if d1.year == d2.year:
            return f"{d1.strftime('%d.%m')} - {d2.strftime('%d.%m.%Y')}"
        return f"{d1.strftime('%m.%Y')} - {d2.strftime('%m.%Y')}"
    return _fmt_d(d1 or d2)


def _map_substeps_std(std_steps: list[str], done_ops: list[dict], open_ops: list[dict]) -> list[dict]:
    out = []
    for step in std_steps:
        s_stems = _stems(step)
        min_hit = 2 if len(s_stems) >= 2 else 1
        matched_done = [o for o in done_ops if s_stems and len(s_stems & _stems(o["text"])) >= min_hit]
        matched_open = [o for o in open_ops if s_stems and len(s_stems & _stems(o["text"])) >= min_hit]
        if matched_done and not matched_open:
            d_min = min((o["first_date"] for o in matched_done if o["first_date"]), default=None)
            d_max = max((o["last_date"] for o in matched_done if o["last_date"]), default=None)
            out.append({"step": step, "state": "done", "date_span": _fmt_span(d_min, d_max)})
        elif matched_open:
            out.append({"step": step, "state": "open", "date_span": ""})
        else:
            out.append({"step": step, "state": "unknown", "date_span": ""})
    return out


def _validate_dag(tasks: list[dict]) -> list[str]:
    ids = [t["id"] for t in tasks]
    if len(ids) != len(set(ids)):
        raise ValueError("Дублирующиеся id в шаблоне")
    id_set, adj = set(ids), {t["id"]: list(t.get("depends_on") or []) for t in tasks}
    for tid, deps in adj.items():
        for d in deps:
            if d not in id_set:
                raise ValueError(f"Нет зависимости {d} для {tid}")
    order, col = [], {}
    def dfs(u: str) -> None:
        col[u] = 1
        for v in adj[u]:
            if col.get(v) == 1:
                raise ValueError(f"Цикл: {u} -> {v}")
            if col.get(v, 0) == 0:
                dfs(v)
        col[u] = 2; order.append(u)
    for tid in ids:
        if col.get(tid, 0) == 0:
            dfs(tid)
    return order


def build_gantt_v4(tmpl: dict, ov_all: dict, by_t: dict[str, list[dict]], today: date | None = None) -> list[dict]:
    ref = today or date.today()
    proj_start = parse_note_date(str(tmpl.get("default_start_date") or ""), "%d.%m.%Y") or date(2020, 5, 1)
    warm = set(int(m) for m in (tmpl.get("warm_months") or [4, 5, 6, 7, 8, 9, 10]))
    in_warm = ref.month in warm
    ov_map, sub_ov = dict(ov_all.get("overrides") or {}), dict(ov_all.get("subtask_overrides") or {})
    tasks = [dict(t) for t in (tmpl.get("tasks") or [])] + [
        dict(x) for x in (ov_all.get("extra_tasks") or []) if isinstance(x, dict) and x.get("id") and x.get("title")
    ]
    topo = _validate_dag(tasks)
    tmap = {t["id"]: t for t in tasks}
    deps_rev = defaultdict(list)
    for t in tasks:
        for d in (t.get("depends_on") or []):
            deps_rev[d].append(t["id"])

    ops_by_id = {tid: _cluster_facts(by_t.get(tid) or [], tid, sub_ov) for tid in topo}

    has_raw_done = {
        tid: any(o["status"] == "done" and not o["is_prep"] for o in ops_by_id[tid])
        or str((ov_map.get(tid) or {}).get("status") or "").lower() == "done"
        for tid in topo
    }
    later_done_cache: dict[str, bool] = {}
    def has_later_done(tid: str) -> bool:
        if tid in later_done_cache:
            return later_done_cache[tid]
        val = any(has_raw_done[b] or has_later_done(b) for b in deps_rev.get(tid, ()))
        later_done_cache[tid] = val
        return val

    earliest_down_cache: dict[str, date | None] = {}
    def earliest_downstream_date(tid: str) -> date | None:
        if tid in earliest_down_cache:
            return earliest_down_cache[tid]
        cands = []
        for b in deps_rev.get(tid, ()):
            for o in ops_by_id[b]:
                if o["first_date"] and o["status"] == "done":
                    cands.append(o["first_date"])
            rec = earliest_downstream_date(b)
            if rec:
                cands.append(rec)
        val = min(cands) if cands else None
        earliest_down_cache[tid] = val
        return val

    res: dict[str, dict] = {}
    for tid in topo:
        t = tmap[tid]
        bd = max(1, int(t.get("duration_days") or 14))
        ops = [o for o in ops_by_id[tid] if o["status"] != "skip"]
        done_ops = [o for o in ops if o["status"] == "done"]
        open_ops = [o for o in ops if o["status"] in ("planned", "active")]
        done_mount = [o for o in done_ops if not o["is_prep"]]
        dated_any = [o for o in ops if o["first_date"] or o["last_date"]]
        std_mapped = _map_substeps_std(list(t.get("substeps_std") or []), done_ops, open_ops)
        ov = ov_map.get(tid) or {}
        ovs = str(ov.get("status") or "").strip().lower()

        later_done = has_later_done(tid)
        if ovs in ("done", "active", "planned", "defer", "skip"):
            status, st_src = ovs, "подтверждено в overrides"
        elif done_mount and not open_ops:
            status, st_src = "done", f"подтверждено по записям ({len(done_ops)} опер.)"
        elif done_ops and open_ops:
            last_open_d = max((o["last_date"] for o in open_ops if o["last_date"]), default=None)
            if last_open_d and (ref - last_open_d).days <= 180:
                status, st_src = "active", f"в работе: {len(done_ops)} готово, {len(open_ops)} открыто"
            elif later_done:
                status, st_src = "done_likely", f"основной этап вероятно завершен ({len(done_ops)} готово; проверьте {len(open_ops)} старых)"
            else:
                status, st_src = "active", f"частично выполнено ({len(done_ops)} готово, {len(open_ops)} открыто)"
        elif done_ops and not done_mount:
            status, st_src = "active", f"закупка/подготовка выполнена ({len(done_ops)}), монтаж не отмечен"
        elif open_ops:
            if any(o["status"] == "active" for o in open_ops):
                status, st_src = "active", f"в процессе ({len(open_ops)} открытых опер.)"
            else:
                status, st_src = "planned", f"запланировано ({len(open_ops)} открытых опер.)"
        elif later_done:
            status, st_src = "done_likely", "вероятно выполнено (в базе зафиксированы более поздние этапы)"
        else:
            status, st_src = "planned", "работы еще не зафиксированы"

        os_dt = parse_note_date(str(ov.get("start") or ""), "%d.%m.%Y")
        oe_dt = parse_note_date(str(ov.get("end") or ""), "%d.%m.%Y")
        dep_ends = [res[d]["end_date"] for d in (t.get("depends_on") or []) if d in res and res[d]["end_date"]]
        dep_min = (max(dep_ends) + timedelta(days=1)) if dep_ends else proj_start

        date_is_est = False
        if status == "skip":
            s_dt = e_dt = None
        elif os_dt and oe_dt and oe_dt >= os_dt:
            s_dt, e_dt = os_dt, oe_dt
        elif os_dt:
            s_dt, e_dt = os_dt, os_dt + timedelta(days=bd - 1)
        elif oe_dt:
            s_dt, e_dt = oe_dt - timedelta(days=bd - 1), oe_dt
        elif dated_any and status in ("done", "done_likely", "active"):
            s_dt = min(o["first_date"] for o in dated_any if o["first_date"])
            e_dt = max(o["last_date"] for o in dated_any if o["last_date"])
            if (e_dt - s_dt).days < bd - 1 and status == "done":
                e_dt = min(ref, s_dt + timedelta(days=bd - 1))
        elif status == "done_likely":
            down_dt = earliest_downstream_date(tid)
            if dep_min < (down_dt or ref):
                s_dt = dep_min
                e_dt = min(s_dt + timedelta(days=bd - 1), (down_dt - timedelta(days=1)) if down_dt and down_dt > s_dt else s_dt + timedelta(days=bd - 1))
            elif down_dt:
                e_dt = down_dt - timedelta(days=1)
                s_dt = max(proj_start, e_dt - timedelta(days=bd - 1))
            else:
                s_dt = min(dep_min, ref - timedelta(days=bd))
                e_dt = s_dt + timedelta(days=bd - 1)
            date_is_est = True
        else:
            s_dt = max(dep_min, ref)
            if t.get("season") == "warm" and not in_warm and not ov.get("winter_ok"):
                ns = date(ref.year + (1 if ref.month > 3 else 0), 4, 1)
                s_dt = max(s_dt, ns)
            e_dt = s_dt + timedelta(days=bd - 1)
            date_is_est = True

        dur = ((e_dt - s_dt).days + 1) if (s_dt and e_dt and e_dt >= s_dt) else 0

        year_segs = []
        if dated_any:
            by_yr: dict[int, list[date]] = defaultdict(list)
            for o in dated_any:
                if o["first_date"]:
                    by_yr[o["first_date"].year].append(o["first_date"])
                if o["last_date"]:
                    by_yr[o["last_date"].year].append(o["last_date"])
            for yr in sorted(by_yr.keys()):
                y1, y2 = min(by_yr[yr]), max(by_yr[yr])
                if (y2 - y1).days < 14:
                    y2 = min(date(yr, 12, 31), y1 + timedelta(days=14))
                year_segs.append({"y": yr, "sIso": _fmt_iso(y1), "eIso": _fmt_iso(y2), "done": any(o["status"] == "done" and (o["first_date"] or date.min).year == yr for o in dated_any)})

        has_urgent = any(o["is_urgent"] for o in open_ops)
        if status == "skip":
            bucket = "skip"
        elif status == "done":
            bucket = "done"
        elif status == "done_likely":
            bucket = "done_likely"
        elif status == "defer":
            bucket = "defer"
        elif has_urgent:
            bucket = "urgent"
        elif status == "active":
            bucket = "now"
        else:
            bucket = "planned"

        res[tid] = {
            **t, "status": status, "bucket": bucket, "st_src": st_src,
            "start_date": s_dt, "end_date": e_dt, "duration_days": dur, "date_is_est": date_is_est,
            "done_ops": done_ops, "open_ops": open_ops, "std_mapped": std_mapped, "year_segs": year_segs,
            "note": str(ov.get("note") or "").strip(),
        }
    return [res[t["id"]] for t in tasks]


def render_mermaid(title: str, scheduled: list[dict]) -> str:
    lines = ["```mermaid", "gantt", f"    title {_clean_mmd(title, 78)}", "    dateFormat YYYY-MM-DD", "    axisFormat %m.%Y", "    todayMarker on"]
    ph = ""
    for it in scheduled:
        if it["status"] == "skip" or not it["start_date"] or not it["end_date"]:
            continue
        if it["phase"] != ph:
            ph = it["phase"]; lines.append(f"    section {_clean_mmd(ph, 52)}")
        tag = {"done": "done, ", "done_likely": "done, ", "urgent": "crit, active, ", "now": "active, "}.get(it["bucket"], "")
        lines.append(f"    {_clean_mmd(it['title'], 52)} :{tag}{it['id']}, {_fmt_iso(it['start_date'])}, {_fmt_iso(it['end_date'])}")
    lines.append("```")
    return "\n".join(lines)


def render_md(tmpl: dict, scheduled: list[dict], sources: list[Path], dropped: int) -> str:
    bk = defaultdict(list)
    for it in scheduled:
        bk[it["bucket"]].append(it)
    act_cnt = sum(1 for it in scheduled if it["bucket"] != "skip")
    lines = [
        GANTT_START,
        f"## 🏗️ Диаграмма Ганта строительства дома (v4, обновлено {datetime.now().strftime('%d.%m.%Y %H:%M')})",
        f"– горизонт: с {tmpl.get('default_start_date', '01.05.2020')} | профильных заметок: {len(sources)} | отброшено старых дат (< 2020): {dropped}",
        f"– итог по {act_cnt} этапам: выполнено {len(bk['done'])}, вероятно выполнено {len(bk['done_likely'])}, в работе {len(bk['now'])}, запланировано {len(bk['planned'])}, срочно {len(bk['urgent'])}",
        "",
        render_mermaid(tmpl.get("project_title") or "Строительство деревянного дома (с 2020 г.)", scheduled),
        "",
        "### Этапы: что сделано и что осталось",
    ]
    b_ru = {"done": "выполнено", "done_likely": "вероятно выполнено (уточнить)", "now": "в работе", "planned": "не выполнено / план", "urgent": "срочно", "defer": "отложено"}
    ph = ""
    for it in scheduled:
        if it["status"] == "skip":
            continue
        if it["phase"] != ph:
            ph = it["phase"]; lines.append(f"#### {ph}")
        est = " (оценка)" if it["date_is_est"] else ""
        lines.append(f"– **{it['title']}** | {b_ru.get(it['bucket'], it['bucket'])} | {_fmt_d(it['start_date'])} - {_fmt_d(it['end_date'])}{est}")
        if it["done_ops"]:
            lines.append("  – сделано:")
            for o in it["done_ops"][:12]:
                cnt_s = f" ({o['count']} зап.)" if o["count"] > 1 else ""
                lines.append(f"    – [x] {_fmt_span(o['first_date'], o['last_date'])}: {o['text']}{cnt_s}")
            if len(it["done_ops"]) > 12:
                lines.append(f"    – ... еще {len(it['done_ops']) - 12} (см. house_gantt.html)")
        open_std = [s["step"] for s in it["std_mapped"] if s["state"] != "done"]
        if it["open_ops"]:
            lines.append("  – осталось (открытые задачи):")
            for o in it["open_ops"][:10]:
                lines.append(f"    – [ ] {_fmt_span(o['first_date'], o['last_date'])}: {o['text']}")
        if open_std and it["bucket"] != "done_likely":
            lines.append("  – не подтверждено в записях (типовые шаги):")
            for st_name in open_std[:6]:
                lines.append(f"    – [?] {st_name}")
    lines.extend(["", GANTT_END])
    return "\n".join(lines).rstrip() + "\n"


def render_evidence(scheduled: list[dict], sources: list[Path]) -> str:
    lines = [f"# Протокол фактов диаграммы Ганта дома v4 ({datetime.now().strftime('%d.%m.%Y %H:%M')})", f"– просканировано заметок: {len(sources)}"]
    for it in scheduled:
        if not it["done_ops"] and not it["open_ops"]:
            continue
        lines.extend(["", f"## {it['id']} - {it['title']} ({_fmt_d(it['start_date'])} - {_fmt_d(it['end_date'])})"])
        for o in it["open_ops"] + it["done_ops"]:
            lines.append(f"– [{o['status']}] {_fmt_span(o['first_date'], o['last_date'])} | {o['count']}x | {', '.join(o['sources'][:3])} | {o['text']}")
    return "\n".join(lines).rstrip() + "\n"


def render_html(title: str, scheduled: list[dict], today: date) -> str:
    b_ru = {"done": "Выполнено", "done_likely": "Вероятно готово", "now": "В работе", "planned": "План", "urgent": "Срочно", "defer": "Отложено"}
    payload = [{
        "id": t["id"], "phase": t["phase"], "title": t["title"], "desc": t.get("description", ""),
        "status": t["status"], "bucket": t["bucket"], "bru": b_ru.get(t["bucket"], t["bucket"]),
        "src": t["st_src"], "est": t["date_is_est"],
        "sIso": _fmt_iso(t["start_date"]) if t["start_date"] else "", "eIso": _fmt_iso(t["end_date"]) if t["end_date"] else "",
        "s": _fmt_d(t["start_date"]), "e": _fmt_d(t["end_date"]), "segs": t["year_segs"],
        "std": t["std_mapped"],
        "done": [{"id": o["op_id"], "t": o["text"], "sp": _fmt_span(o["first_date"], o["last_date"]), "cnt": o["count"]} for o in t["done_ops"][:20]],
        "doneMore": max(0, len(t["done_ops"]) - 20),
        "open": [{"id": o["op_id"], "t": o["text"], "sp": _fmt_span(o["first_date"], o["last_date"]), "cnt": o["count"]} for o in t["open_ops"][:20]],
    } for t in scheduled if t["status"] != "skip"]
    skips = json.dumps([{"id": t["id"], "status": "skip"} for t in scheduled if t["status"] == "skip"], ensure_ascii=False)
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>
:root{{--done:#15803d;--likely:#65a30d;--now:#d97706;--planned:#2563eb;--urgent:#b91c1c;--defer:#64748b}}
*{{box-sizing:border-box}}body{{font-family:"Segoe UI",Arial,sans-serif;margin:14px;background:#f3f4f6;color:#1f2937}}
.wrap{{max-width:1520px;margin:0 auto;background:#fff;border:1px solid #d1d5db;border-radius:12px;padding:18px}}
h1{{margin:0 0 4px;font-size:21px}}.meta{{color:#4b5563;font-size:12.5px;margin-bottom:12px}}
.kpis{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}}
.kpi{{background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #64748b;border-radius:8px;padding:7px 13px;font-size:12px;min-width:140px;cursor:pointer}}
.kpi b{{display:block;font-size:18px}}.kpi.done{{border-left-color:var(--done)}}.kpi.likely{{border-left-color:var(--likely)}}.kpi.now{{border-left-color:var(--now)}}.kpi.planned{{border-left-color:var(--planned)}}.kpi.urgent{{border-left-color:var(--urgent)}}
.tb{{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px}}
button,select,input[type=search]{{font-size:12px;border:1px solid #cbd5e1;border-radius:6px;padding:5px 10px;background:#fff}}
button{{cursor:pointer}}button.primary,button.active{{background:#1e3a5f;color:#fff;border-color:#1e3a5f}}
.toast{{font-size:12px;color:#15803d;font-weight:600}}
.gh,.row{{display:grid;grid-template-columns:410px 1fr;gap:12px;align-items:center}}
.gh{{border-bottom:2px solid #cbd5e1;padding:6px 0;font-size:11.5px;color:#475569;position:sticky;top:0;background:#fff;z-index:4}}
.axis{{position:relative;height:22px}}.tick{{position:absolute;top:0;font-size:10.5px;border-left:1px solid #cbd5e1;padding-left:4px;color:#334155;font-weight:600}}
.ph{{background:#e5e7eb;padding:6px 10px;font-weight:600;font-size:13px;margin-top:8px;border-radius:4px}}
.tw{{border-bottom:1px solid #e5e7eb}}.row{{padding:6px 4px;font-size:12px}}.row:hover{{background:#f8fafc}}
.lbl{{display:flex;gap:7px;align-items:flex-start}}.eb{{width:22px;height:22px;padding:0;line-height:18px;flex-shrink:0}}
.lbl small{{display:block;color:#64748b;font-size:11px;margin-top:1px}}
.tag{{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;margin-right:4px;color:#fff}}
.tag.done{{background:var(--done)}}.tag.done_likely{{background:var(--likely)}}.tag.now{{background:var(--now)}}.tag.planned{{background:var(--planned)}}.tag.urgent{{background:var(--urgent)}}.tag.defer{{background:var(--defer)}}
.tr{{position:relative;height:24px;background:#f8fafc;border-radius:4px;overflow:hidden}}
.bar-bg{{position:absolute;top:7px;height:10px;border-radius:3px;opacity:.28;min-width:6px}}
.bar-bg.done{{background:var(--done)}}.bar-bg.done_likely{{background:repeating-linear-gradient(45deg,var(--likely),var(--likely) 5px,#fff 5px,#fff 8px);opacity:.7;border:1px solid var(--likely)}}
.bar-bg.now{{background:var(--now)}}.bar-bg.planned{{background:var(--planned);opacity:.55}}.bar-bg.urgent{{background:var(--urgent)}}.bar-bg.defer{{background:var(--defer)}}
.seg{{position:absolute;top:4px;height:16px;border-radius:3px;min-width:7px}}
.seg.done{{background:var(--done)}}.seg.active{{background:var(--now)}}
.tl{{position:absolute;top:0;bottom:0;width:2px;background:#dc2626;z-index:2;pointer-events:none}}
.det{{background:#f8fafc;border-top:1px dashed #cbd5e1;padding:10px 14px 12px 32px;font-size:12px}}
.cols{{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:8px}}
@media(max-width:900px){{.cols{{grid-template-columns:1fr}}}}
.box{{background:#fff;border:1px solid #e2e8f0;border-radius:7px;padding:9px 11px}}
.box h4{{margin:0 0 6px;font-size:12.5px}}.box ul{{margin:0;padding-left:16px;line-height:1.45}}.box li{{margin-bottom:3px}}
.box.ok h4{{color:#166534}}.box.todo h4{{color:#1e40af}}.dt{{color:#64748b;font-size:11px;margin-right:4px}}
.cnt{{color:#94a3b8;font-size:10.5px;margin-left:4px}}.hdr-ctrl{{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}}
</style></head><body><div class="wrap">
<h1>{html.escape(title)} (с 2020 года)</h1>
<div class="meta">Сформировано: {datetime.now().strftime("%d.%m.%Y %H:%M")} | Сегодня: {_fmt_d(today)} | Компактная диаграмма Ганта: только этапы, реальные сроки 2020-2027, что сделано и что осталось (без дневниковой прозы)</div>
<div class="kpis" id="kpis"></div>
<div class="tb">
  <button class="primary" id="bDl">Сохранить overrides JSON</button>
  <button id="bCp">Копировать JSON</button>
  <button id="bRs">Сбросить правки</button>
  <span style="margin-left:8px;font-size:12px">Ось времени:</span>
  <button class="active" data-rng="all">2020 - 2027</button>
  <button data-rng="early">2020 - 2023</button>
  <button data-rng="recent">2024 - 2027</button>
  <input type="search" id="q" placeholder="Поиск этапа...">
  <button id="bExp">Раскрыть все</button><button id="bCol">Свернуть</button>
  <span class="toast" id="toast"></span>
</div>
<div class="gh"><div>Этап строительства (нажмите ▸: сделано / не сделано)</div><div class="axis" id="axis"></div></div>
<div id="rows"></div></div>
<script>
const raw={data}, skips={skips}, todayIso="{_fmt_iso(today)}";
let flt="all", rng="all", qTxt="";
const exp=new Set(), mOv={{}};
const pIso=s=>{{if(!s)return null;const a=s.split("-");return new Date(+a[0],+a[1]-1,+a[2]);}};
const tDt=pIso(todayIso);
const toast=m=>{{const e=document.getElementById("toast");e.textContent=m;setTimeout(()=>e.textContent="",3200);}};
const bRu={{done:"Выполнено",done_likely:"Вероятно готово",now:"В работе",planned:"План",urgent:"Срочно",defer:"Отложено",skip:"Пропустить"}};
const eff=()=>raw.map(t=>{{
  if(!mOv[t.id])return t;
  const st=mOv[t.id].status;
  const bk={{done:"done",active:"now",planned:"planned",defer:"defer",skip:"skip"}}[st]||st;
  return Object.assign({{}},t,{{status:st,bucket:bk,bru:bRu[bk]||bk,src:"изменено вручную"}});
}});
const mkOv=()=>{{
  const ov={{}}; skips.forEach(x=>ov[x.id]={{status:"skip"}});
  raw.forEach(t=>{{if(mOv[t.id])ov[t.id]=mOv[t.id];else if(t.src==="подтверждено в overrides")ov[t.id]={{status:t.status}};}});
  return JSON.stringify({{comment:"house_gantt.html v4",overrides:ov,extra_tasks:[]}},null,2);
}};
function getBounds(list){{
  if(rng==="early")return[new Date(2020,0,1),new Date(2023,11,31)];
  if(rng==="recent")return[new Date(2024,0,1),new Date(2027,5,30)];
  let mn=new Date(2020,0,1), mx=new Date(2027,5,30);
  list.forEach(t=>{{const s=pIso(t.sIso),e=pIso(t.eIso);if(s&&s<mn)mn=s;if(e&&e>mx)mx=e;}});
  return[mn,mx];
}}
function draw(){{
  const all=eff().filter(t=>t.status!=="skip");
  const cnt=k=>all.filter(t=>t.bucket===k).length;
  document.getElementById("kpis").innerHTML=
    `<div class="kpi" data-f="all"><b>${{all.length}}</b><span>этапов всего</span></div>`+
    `<div class="kpi done" data-f="done"><b>${{cnt("done")}}</b><span>выполнено</span></div>`+
    `<div class="kpi likely" data-f="done_likely"><b>${{cnt("done_likely")}}</b><span>вероятно готово</span></div>`+
    `<div class="kpi now" data-f="now"><b>${{cnt("now")}}</b><span>в работе</span></div>`+
    `<div class="kpi planned" data-f="planned"><b>${{cnt("planned")}}</b><span>не выполнено / план</span></div>`+
    `<div class="kpi urgent" data-f="urgent"><b>${{cnt("urgent")}}</b><span>срочно</span></div>`;
  document.querySelectorAll("#kpis .kpi").forEach(el=>{{el.onclick=()=>{{flt=el.dataset.f;draw();}};}});
  const q=qTxt.trim().toLowerCase();
  const list=all.filter(t=>(flt==="all"||t.bucket===flt)&&(!q||(t.title+" "+t.desc).toLowerCase().includes(q)));
  const [minD,maxD]=getBounds(all), totD=Math.max(1,Math.round((maxD-minD)/864e5)+1);
  const ax=document.getElementById("axis"); ax.innerHTML="";
  for(let y=minD.getFullYear();y<=maxD.getFullYear();y++){{
    const yd=new Date(y,0,1); const p=(yd-minD)/864e5/totD*100;
    if(p>=-1&&p<=97)ax.insertAdjacentHTML("beforeend",`<div class="tick" style="left:${{Math.max(0,p).toFixed(2)}}%">${{y}}</div>`);
  }}
  const tP=(tDt-minD)/864e5/totD*100, showT=tP>=0&&tP<=100;
  const root=document.getElementById("rows"); root.innerHTML="";
  let cPh="";
  list.forEach(t=>{{
    if(t.phase!==cPh){{cPh=t.phase;const ph=document.createElement("div");ph.className="ph";ph.textContent=cPh;root.appendChild(ph);}}
    const tw=document.createElement("div"); tw.className="tw";
    const row=document.createElement("div"); row.className="row";
    const lbl=document.createElement("div"); lbl.className="lbl";
    const eb=document.createElement("button"); eb.className="eb"; eb.textContent=exp.has(t.id)?"▾":"▸";
    eb.onclick=()=>{{exp.has(t.id)?exp.delete(t.id):exp.add(t.id);draw();}};
    const bx=document.createElement("div");
    const tlEl=document.createElement("div"); tlEl.style.cssText="font-weight:600;cursor:pointer"; tlEl.textContent=t.title; tlEl.onclick=()=>eb.click();
    const sm=document.createElement("small");
    sm.innerHTML=`<span class="tag ${{t.bucket}}">${{t.bru}}</span>${{t.s}} - ${{t.e}}${{t.est?" (оценка)":""}} | готово: ${{t.done.length}}${{t.doneMore?"+"+t.doneMore:""}}, ост.: ${{t.open.length}}`;
    bx.appendChild(tlEl); bx.appendChild(sm); lbl.appendChild(eb); lbl.appendChild(bx);
    const tr=document.createElement("div"); tr.className="tr";
    if(showT)tr.insertAdjacentHTML("beforeend",`<div class="tl" style="left:${{tP.toFixed(2)}}%" title="Сегодня: {_fmt_d(today)}"></div>`);
    const sD=pIso(t.sIso), eD=pIso(t.eIso);
    if(sD&&eD&&eD>=minD&&sD<=maxD){{
      const cs=sD<minD?minD:sD, ce=eD>maxD?maxD:eD;
      const lp=Math.max(0,(cs-minD)/864e5/totD*100), wp=Math.max(.8,((ce-cs)/864e5+1)/totD*100);
      tr.insertAdjacentHTML("beforeend",`<div class="bar-bg ${{t.bucket}}" style="left:${{lp.toFixed(2)}}%;width:${{Math.min(100-lp,wp).toFixed(2)}}%" title="${{t.title}} (${{t.s}} - ${{t.e}})"></div>`);
    }}
    (t.segs||[]).forEach(sg=>{{
      const sd=pIso(sg.sIso), ed=pIso(sg.eIso);
      if(sd&&ed&&ed>=minD&&sd<=maxD){{
        const cs=sd<minD?minD:sd, ce=ed>maxD?maxD:ed;
        const lp=Math.max(0,(cs-minD)/864e5/totD*100), wp=Math.max(.9,((ce-cs)/864e5+1)/totD*100);
        tr.insertAdjacentHTML("beforeend",`<div class="seg ${{sg.done?"done":"active"}}" style="left:${{lp.toFixed(2)}}%;width:${{Math.min(100-lp,wp).toFixed(2)}}%" title="${{sg.y}} г. - факт работ"></div>`);
      }}
    }});
    row.appendChild(lbl); row.appendChild(tr); tw.appendChild(row);
    if(exp.has(t.id)){{
      const det=document.createElement("div"); det.className="det";
      const hc=document.createElement("div"); hc.className="hdr-ctrl";
      const ds=document.createElement("div"); ds.innerHTML=`<b>Этап:</b> `; ds.appendChild(document.createTextNode(t.desc||t.src));
      const sel=document.createElement("select");
      [["","Изменить статус этапа..."],["done","Выполнено"],["active","В работе"],["planned","В план / не выполнено"],["defer","Отложить"],["skip","Исключить из графика"]].forEach(([v,l])=>{{const o=document.createElement("option");o.value=v;o.textContent=l;sel.appendChild(o);}});
      sel.onchange=()=>{{if(!sel.value)return;mOv[t.id]={{status:sel.value}};draw();toast("Статус обновлен - нажмите 'Сохранить overrides JSON'");}};
      hc.appendChild(ds); hc.appendChild(sel); det.appendChild(hc);
      const cols=document.createElement("div"); cols.className="cols";
      const bOk=document.createElement("div"); bOk.className="box ok";
      bOk.innerHTML="<h4>✅ Сделано (ключевые факты)</h4>";
      const ulOk=document.createElement("ul");
      if(t.done.length){{t.done.forEach(o=>{{const li=document.createElement("li");li.innerHTML=`<span class="dt">${{o.sp}}</span>`;li.appendChild(document.createTextNode(o.t));if(o.cnt>1)li.insertAdjacentHTML("beforeend",`<span class="cnt">(${{o.cnt}} зап.)</span>`);ulOk.appendChild(li);}});}}
      else{{(t.std||[]).filter(s=>s.state==="done").forEach(s=>{{const li=document.createElement("li");li.textContent=s.step;ulOk.appendChild(li);}});}}
      if(!ulOk.children.length)ulOk.innerHTML=`<li style="color:#64748b">${{t.bucket==="done_likely"?"вероятно выполнено до последующих этапов - подтвердите вручную":"подтвержденных записей пока нет"}}</li>`;
      bOk.appendChild(ulOk);
      if(t.doneMore>0)bOk.insertAdjacentHTML("beforeend",`<div style="font-size:11px;color:#64748b;margin-top:4px">... и еще ${{t.doneMore}} операций (полный список в handoff/house_gantt_evidence.md)</div>`);

      const bTodo=document.createElement("div"); bTodo.className="box todo";
      bTodo.innerHTML="<h4>☐ Не сделано / предстоит проверить</h4>";
      const ulTd=document.createElement("ul");
      t.open.forEach(o=>{{const li=document.createElement("li");li.innerHTML=`<span class="dt">${{o.sp}}</span>`;li.appendChild(document.createTextNode(o.t));ulTd.appendChild(li);}});
      (t.std||[]).filter(s=>s.state!=="done").forEach(s=>{{const li=document.createElement("li");li.style.color="#475569";li.textContent=s.step+" (типовой шаг)";ulTd.appendChild(li);}});
      if(!ulTd.children.length)ulTd.innerHTML=`<li style="color:#15803d">открытых работ по этому этапу не осталось</li>`;
      bTodo.appendChild(ulTd);
      cols.appendChild(bOk); cols.appendChild(bTodo); det.appendChild(cols); tw.appendChild(det);
    }}
    root.appendChild(tw);
  }});
}}
document.querySelectorAll("button[data-rng]").forEach(b=>{{b.onclick=()=>{{rng=b.dataset.rng;document.querySelectorAll("button[data-rng]").forEach(x=>x.classList.toggle("active",x===b));draw();}};}});
document.getElementById("q").oninput=e=>{{qTxt=e.target.value;draw();}};
document.getElementById("bExp").onclick=()=>{{raw.forEach(t=>exp.add(t.id));draw();}};
document.getElementById("bCol").onclick=()=>{{exp.clear();draw();}};
document.getElementById("bDl").onclick=()=>{{const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([mkOv()],{{type:"application/json;charset=utf-8"}}));a.download="house_gantt_overrides.json";a.click();toast("Скачано - положите в C:\\\\ObsidianSync\\\\config\\\\");}};
document.getElementById("bCp").onclick=async()=>{{try{{await navigator.clipboard.writeText(mkOv());toast("JSON скопирован");}}catch(e){{toast("Нажмите кнопку скачивания");}}}};
document.getElementById("bRs").onclick=()=>{{Object.keys(mOv).forEach(k=>delete mOv[k]);draw();toast("Правки сброшены");}};
draw();
</script></body></html>"""


def _upsert_hub(hub: Path, block: str) -> bool:
    raw = hub.read_text(encoding="utf-8-sig", errors="ignore")
    fm, body = split_frontmatter(raw)
    nb = re.sub(rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}", lambda _: block.strip(), body, count=1) if (GANTT_START in body and GANTT_END in body) else ((body.rstrip() + "\n\n---\n\n" + block.strip() + "\n") if body.strip() else (block.strip() + "\n"))
    nr = (fm + nb) if fm else nb
    if nr == raw:
        return False
    backup_file(hub, tag="house_gantt"); atomic_write_text(hub, nr)
    return True


def _export_xlsx(scheduled: list[dict], path: Path) -> bool:
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return False
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = "Диаграмма Ганта (2020-2027)"
    hf, hfn = PatternFill("solid", fgColor="1E3A5F"), Font(bold=True, color="FFFFFF")
    h1 = ["Этап", "Задача", "Статус", "Начало", "Окончание", "Оценка?", "Сделано (ключевые факты)", "Не сделано / осталось"]
    ws.append(h1)
    for col in range(1, len(h1) + 1):
        c = ws.cell(1, col); c.fill = hf; c.font = hfn; c.alignment = Alignment(horizontal="center")
    fills = {"done": PatternFill("solid", fgColor="D1FAE5"), "done_likely": PatternFill("solid", fgColor="ECFCCB"), "now": PatternFill("solid", fgColor="FEF3C7"), "planned": PatternFill("solid", fgColor="DBEAFE"), "urgent": PatternFill("solid", fgColor="FEE2E2")}
    b_ru = {"done": "Выполнено", "done_likely": "Вероятно готово", "now": "В работе", "planned": "План", "urgent": "Срочно", "defer": "Отложено"}
    for it in scheduled:
        if it["status"] == "skip":
            continue
        done_txt = "\n".join(f"{_fmt_span(o['first_date'], o['last_date'])}: {o['text']}" for o in it["done_ops"][:8])
        open_items = [f"{_fmt_span(o['first_date'], o['last_date'])}: {o['text']}" for o in it["open_ops"][:8]]
        open_items.extend(s["step"] for s in it["std_mapped"] if s["state"] != "done" and len(open_items) < 8)
        ws.append([it["phase"], it["title"], b_ru.get(it["bucket"], it["bucket"]), _fmt_d(it["start_date"]), _fmt_d(it["end_date"]), "да" if it["date_is_est"] else "нет", done_txt, "\n".join(open_items)])
        if it["bucket"] in fills:
            ws.cell(ws.max_row, 3).fill = fills[it["bucket"]]
        ws.cell(ws.max_row, 7).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(ws.max_row, 8).alignment = Alignment(wrap_text=True, vertical="top")
    for i, w in enumerate((30, 40, 16, 12, 12, 9, 48, 44), 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = "A2"
    path.parent.mkdir(parents=True, exist_ok=True); wb.save(str(path))
    return True


def run_house_gantt(apply_to_note: bool = False) -> dict:
    with _FileLock(LOCK_PATH):
        cfg = load_config(); vindex = FullVaultIndex.build(cfg)
        tmpl = _load_json(TEMPLATE_PATH, {})
        if not tmpl.get("tasks"):
            raise RuntimeError(f"Шаблон отсутствует: {TEMPLATE_PATH}")
        ov = _load_json(OVERRIDES_PATH, {"overrides": {}, "subtask_overrides": {}, "extra_tasks": []})
        facts, srcs, hub, dropped = _collect_facts(cfg, vindex, tmpl)
        by_t = _match_facts_to_tasks(facts, tmpl["tasks"])
        sched = build_gantt_v4(tmpl, ov, by_t)
        md = render_md(tmpl, sched, srcs, dropped)
        REPORT_MD_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(REPORT_MD_PATH, md)
        atomic_write_text(EVIDENCE_MD_PATH, render_evidence(sched, srcs))
        atomic_write_text(REPORT_HTML_PATH, render_html(tmpl.get("project_title") or "Строительство деревянного дома", sched, date.today()))
        x_ok = _export_xlsx(sched, REPORT_XLSX_PATH)
        upd = _upsert_hub(hub, md) if (apply_to_note and hub and hub.exists()) else False
        return {"hub": str(hub) if hub else "", "upd": upd, "srcs": len(srcs), "facts": len(facts), "dropped": dropped, "xlsx": x_ok, "md": md}


def run_selftest() -> None:
    tmpl = _load_json(TEMPLATE_PATH, {})
    assert tmpl.get("tasks") and len(_validate_dag(tmpl["tasks"])) == len(tmpl["tasks"])
    s1 = "работал Бельков Женя со своим помощником Сергеем. Укладывали кровлю на веранду. Наелся мяса так, что было тяжело дышать."
    c1 = _distill_clauses(s1, is_diary=True)
    assert len(c1) == 1 and "кровлю на веранду" in c1[0]["text"] and "мяса" not in c1[0]["text"] and "Бельков" not in c1[0]["text"], f"FAIL s1: {c1}"

    s2 = "Выехал в Тарасково в районе 16:00. Туда приехал в 16:45. Успел переодеться и приехала Катерина. У них в самом разгаре работа по сборке веранды! Надел сегодня сапоги! Очень тепло и комфортно работать было и ходить! Позаимствовал их у Олега."
    c2 = _distill_clauses(s2, is_diary=True)
    assert len(c2) == 1 and "сборка веранды" in c2[0]["text"] and "Катерина" not in c2[0]["text"] and "сапоги" not in c2[0]["text"], f"FAIL s2: {c2}"

    s3 = "Также переделал лестницу для входа на веранду. Была очень крутая. Теперь, кажется, надежнее. Время покажет."
    c3 = _distill_clauses(s3, is_diary=True)
    assert len(c3) == 1 and "лестницу" in c3[0]["text"] and "время покажет" not in c3[0]["text"].lower(), f"FAIL s3: {c3}"

    assert _distill_clauses("Этап работы Веранда", is_diary=False) == []
    assert _distill_clauses("**9. Терраса, участок и ввод в эксплуатацию**", is_diary=False) == []
    assert _distill_clauses("Доски 200x50 лиственница - 2 шт. (одна винтом, вторая - на террасе).", is_diary=False) == []

    echo = f"Текст\n{GANTT_START}\n**9. Терраса**\n{GANTT_END}\nПосле"
    assert "Терраса" not in _strip_gantt_block(echo) and "После" in _strip_gantt_block(echo)

    by_m = {
        "f4_pour": [{"date": date(2020, 7, 15), "source": "15.07.2020", "section": "", "is_diary": True, "text": "залил фундамент", "status": "done", "is_cb": True, "is_prep": False, "is_urgent": False}],
        "s3_walls": [{"date": date(2021, 8, 10), "source": "10.08.2021", "section": "", "is_diary": True, "text": "собрали стены сруба", "status": "done", "is_cb": True, "is_prep": False, "is_urgent": False}],
        "x1_terrace": [
            {"date": date(2024, 11, 1), "source": "01.11.2024", "section": "", "is_diary": True, "text": "сборка веранды", "status": "done", "is_cb": False, "is_prep": False, "is_urgent": False},
            {"date": date(2025, 6, 29), "source": "29.06.2025", "section": "", "is_diary": True, "text": "укладывали кровлю на веранду", "status": "done", "is_cb": False, "is_prep": False, "is_urgent": False},
        ],
    }
    sc = build_gantt_v4(tmpl, {"overrides": {}}, by_m, today=date(2026, 12, 17))
    sm = {x["id"]: x for x in sc}
    assert sm["f4_pour"]["start_date"].year == 2020 and sm["f4_pour"]["bucket"] == "done"
    assert sm["s3_walls"]["start_date"].year == 2021 and sm["s3_walls"]["bucket"] == "done"
    assert sm["x1_terrace"]["start_date"].year == 2024 and sm["x1_terrace"]["end_date"].year == 2025
    assert sm["p1_project"]["bucket"] == "done_likely" and sm["p1_project"]["start_date"].year == 2020
    ht = render_html("Тест", sc, date(2026, 12, 17))
    assert "2020 - 2027" in ht and "Сделано" in ht and "Не сделано" in ht
    print("[SELFTEST house_gantt v4] PASS (фильтр дневниковой прозы, анти-эхо, реальная шкала 2020-2027 OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        run_selftest(); return
    r = run_house_gantt(args.apply)
    print(f"[HOUSE_GANTT v4] Хаб: {r['hub'] or 'не найден'} | встроено: {r['upd']}", flush=True)
    print(f"[HOUSE_GANTT v4] Заметок: {r['srcs']} | тех. фактов: {r['facts']} | отброшено дат < 2020: {r['dropped']}", flush=True)
    print(f"[HOUSE_GANTT v4] HTML: {REPORT_HTML_PATH} | MD: {REPORT_MD_PATH} | Evidence: {EVIDENCE_MD_PATH} | XLSX: {REPORT_XLSX_PATH if r['xlsx'] else 'нет openpyxl'}", flush=True)
    print("\n" + r["md"][:3500], flush=True)


if __name__ == "__main__":
    main()
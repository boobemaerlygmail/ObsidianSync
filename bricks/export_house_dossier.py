from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections import defaultdict, deque
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    FENCE,
    WIKILINK_RE,
    FullVaultIndex,
    atomic_write_text,
    load_config,
    norm_dedup_key,
    parse_note_date,
    redact_passwords_only,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
OUT_PATH = HANDOFF_DIR / "HOUSE_ALL_DATA_EXPORT.md"
LOCK_PATH = HANDOFF_DIR / ".export_house_dossier.lock"

MIN_YEAR = 2020
GANTT_START = "<!-- HOUSE_GANTT_START -->"
GANTT_END = "<!-- HOUSE_GANTT_END -->"
AUTO_BLOCK_RE = re.compile(
    rf"{re.escape(GANTT_START)}[\s\S]*?{re.escape(GANTT_END)}",
    flags=re.IGNORECASE,
)

SKIP_DIR_NAMES = {".obsidian", ".trash", ".git", "backups", "handoff", "__pycache__", "node_modules"}
CALENDAR_STEM_RE = re.compile(
    r"^(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}|неделя с |план на |анализ неделя|итоги недели|итоги месяца)",
    flags=re.IGNORECASE,
)
PRIVATE_STEM_RE = re.compile(r"(?:парол|аккаунт|харада|токен|ключ\w*\s+api|банк\w*\s+карт|логин)", flags=re.IGNORECASE)

# Строго чужие домены (не имеющие отношения к строительству личного дома)
FOREIGN_STEMS = {
    "машин", "автосервис", "обслуживание машины", "требуется сделать в машине", "бенз",
    "игорь шистов", "правый поворот", "автоград", "спектр",
    "савчука", "коммунальные платежи", "фссп", "исполнительные производства",
    "мои правовые и судебные дела", "иск на противоправные действия груздевой",
    "сохранение прожиточного минимума на пзго",
    "пзго", "зарплата на пзго", "должностные инструкции", "график смен",
    "финансовый учет", "архитектор", "системные инструкции lego",
    "контроль и отложенные задачи",
}

# рямые начальные якоря (профильные заметки дома)
SEED_STEMS = (
    "ой дом", "пол", "зал", "Сруб", "Тарасково", "аправляющая для фрезера",
    "подвал", "огреб", "Терраса", "еранда", "рыльцо", "орота", "абор",
    "азификация", "аз", "Скважина", "олодец", "отельная", "топление",
    "лектрика", "Септик", "анализация", "одоснабжение", "рыша", "ровля",
    "ундамент", "часток", "кна", "вери", "естница", "отолок", "ардеробная",
    "лан строительства дома", "Строительство дома", "юджет дома",
)

# оиск несвязанных профильных заметок по имени файла или папки
HOUSE_STEM_RE = re.compile(
    r"(?:мой\s+дом|дом\s+в\s+тараск|тарасков|строительств\w*\s+дом|сруб|фундамент|подвал|погреб|"
    r"веранд|террас|крыльц|стропил|обрешетк|кровл|крыш|окосячк|обсад|конопатк|теплый\s+шов|"
    r"усадк|шлифовк|rubio|monocoat|фрезер|циркуляр|торцовк|плинтус|наличник|вагонк|"
    r"имитац\w*\s+брус|пароизоляц|ветрозащ|минват|эковат|фальшпол|септик|канализац|"
    r"скважин|водоснабж|газифик|\bгаз\b|котельн|\bкотел\b|отоплен|дымоход|вентиляц|"
    r"электрощит|проводк|заземлен|отмостк|ливневк|забор|калитк|\bворот[аы]\b|белобородов|"
    r"\bпол\b|\bполы\b|\bзала?\b|\bпотолок\b|лестниц|гардеробн|titan|шкурт|шканты|нагел|\bджут\b)",
    flags=re.IGNORECASE,
)

# Широкий строительный фильтр для дневников (включает все упомянутые узлы и материалы)
HOUSE_DIARY_RE = re.compile(
    r"(?:мой\s+дом|моего\s+дома|тарасков|сруб\w*|брус\w*|бревн\w*|венц\w*|шкант\w*|нагел\w*|джут\w*|"
    r"фундамент\w*|подвал\w*|погреб\w*|гараж\w*|опалубк\w*|арматур\w*|бетонир\w*|залил\w*\s+бетон|"
    r"блок\w*\s+(?:из\s+подвал|между\s+блок|выстав\w*|оторват)|"
    r"цокол\w*|отмостк\w*|дренаж\w*|ливневк\w*|септик\w*|канализац\w*|выгребн\w*|"
    r"скважин\w*|колодц\w*|водоснабж\w*|ввод\w*\s+вод\w*|греющ\w*\s+кабел|бойлер\w*|гидроаккумулятор\w*|"
    r"газификац\w*|газов\w*|\bгаз\b|газгольдер\w*|котельн\w*|котел\w*|радиатор\w*|теплый\s+пол|"
    r"отоплен\w*|дымоход\w*|печ[ьи]\b|вентиляц\w*|"
    r"электрощит\w*|проводк\w*|кабел\w*\s+ввг|заземлен\w*|автомат\w*\s+в\s+щит|узо\b|"
    r"стропил\w*|мауэрлат\w*|фронтон\w*|обрешетк\w*|контробрешетк\w*|кровл\w*|крыш\w*|металлочерепиц\w*|"
    r"профнастил\w*|водосток\w*|снегозадерж\w*|софит\w*|конек\b|коньк\w*|навес\w*|"
    r"усадк\w*|компенсатор\w*|обсад\w*|окосячк\w*|выпил\w*\s+проем|стеклопакет\w*|"
    r"окн[аое]\b|окон\w*|входн\w*\s+двер|межкомнатн\w*\s+двер|"
    r"конопатк\w*|теплый\s+шов|вилатерм\w*|шлифовк\w*|отшлиф\w*|торц\w*|rubio|monocoat|антисепт\w*|огнебио\w*|"
    r"балк\w*\s+перекрыт|матки\b|лаг[иа]\b|чернов\w*\s+пол|чистов\w*\s+пол|фальшпол\w*|мембран\w*|"
    r"пароизоляц\w*|ветрозащ\w*|минват\w*|эковат\w*|утеплител\w*|утепл\w*\s+(?:пол|потолок|стен|ворот|подвал|дом|веранд)|"
    r"доск\w*\s+(?:пол|террас|листвен)|половой\s+доск|лиственниц\w*|клей\s+titan|\btitan\b|"
    r"работа\s+с\s+полом|(?:положил\w*|уложил\w*|доделал\w*|клеил\w*|шлиф\w*|покрыл\w*|утепл\w*|занимал\w*)\s+[^.\n]{0,18}\b(?:пол|пола|полы|полом)\b|"
    r"\bпол\b\s+(?:в\s+(?:дом|зал|спальн|кухн|комнат|прихож|гардероб)|над\s+ворот)|"
    r"потолок\w*|потолк\w*|вагонк\w*|имитац\w*\s+брус|плинтус\w*|наличник\w*|галтел\w*|"
    r"фрезер\w*|направляющ\w*\s+для\s+фрезера|циркуляр\w*|торцовк\w*|шлифмашин\w*|орбиталк\w*|"
    r"гардеробн\w*|\bзале\b|\bзал\b|лестниц\w*|ступен\w*|перил\w*|балясин\w*|"
    r"террас\w*|веранд\w*|крыльц\w*|ворот[аы]\b|забор\w*|секц\w*\s+на\s+забор|столб\w*\s+(?:забор|ворот)|"
    r"калитк\w*|белобородов\w*|штор\w*\s+(?:на|над)\s+ворот|трос\w*\s+для\s+.*штор|"
    r"каток\w*|выравнив\w*\s+участ|отсыпк\w*|щебен\w*|песок\w*|геотекстил\w*|дорожк\w*|парковк\w*|"
    r"планировк\w*\s+дом|проект\w*\s+дом|стройк\w*|строительств\w*)",
    flags=re.IGNORECASE,
)

# Строго чужой контекст в строках дневника (исключаем только очевидный мусор)
DIARY_HARD_EXCLUDE_RE = re.compile(
    r"(?:гребенюк|разбор\w*\s*-\s*девушка|млн\.?\s*руб\.?\s*в\s*год|"
    r"\bдтп\b|протокол\s+дтп|пзго|должностн\w*\s+инструкц|начальник\s+охраны|бригадир\w*|контролер\w*\s+кпп|"
    r"фссп|гуфссп|пристав\w*|исполнительн\w*\s+производ|судебн\w*\s+приказ|"
    r"савчука|показания\s+счетчиков|\bхвс\b|\bгвс\b|электроэнергия\s*:\s*\d|"
    r"замена\s+масла|маслян\w*\s+фильтр|ремень\s+грм|свеч\w*\s+зажиган|тормозн\w*\s+жидкост|"
    r"аккор\w*|шистов\w*|автосервис|правый\s+поворот|автоград\w*|бензонасос\w*|глушител\w*|"
    r"тренажерн\w*\s+зал|спортивн\w*\s+зал|кинозал\w*|конференц-зал\w*|актов\w*\s+зал|зал\w*\s+суд|"
    r"obsidian|telegram|powershell|python|gemini|нейросет\w*|sync_reflection|"
    r"сливочн\w*\s+масл|растительн\w*\s+масл|подсолнечн\w*\s+масл|оливков\w*\s+масл|"
    r"окн[оа]\s+(?:браузер|программ|терминал|консол|powershell|obsidian|чата|чат\w*))",
    flags=re.IGNORECASE,
)

SECRET_RE = re.compile(r"(?:\bAIza[0-9A-Za-z\-_]{25,}\b|\bsk-[0-9A-Za-z\-_]{20,}\b|\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b)")
SECRET_KV_RE = re.compile(r"(?i)((?:api_key|api_token|bot_token|password|secret|passwd|token)\s*[:=]\s*['\"]?)([^'\"\s,;]{8,})")
SKIP_SECTIONS = ("уведомления обработки", "сводка изменений", "исчерпывающий ответ")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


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
                        raise RuntimeError(f"роцесс уже запущен ({self.path.name})") from exc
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


def _indent_len(ln: str) -> int:
    exp = ln.expandtabs(4)
    return len(exp) - len(exp.lstrip(" "))


def _clean_text(text: str) -> str:
    txt = redact_passwords_only(text or "")
    txt = SECRET_RE.sub("bot***", txt)
    txt = SECRET_KV_RE.sub(lambda m: m.group(0) if m.group(2).startswith("bot***") else m.group(1) + "bot***", txt)
    return txt


def _is_skipped_dir(p: Path, vault_root: Path) -> bool:
    try:
        rel_parts = p.relative_to(vault_root).parts[:-1]
    except ValueError:
        return False
    return any(part.lower() in SKIP_DIR_NAMES or part.startswith(".") for part in rel_parts)


def _is_foreign_or_private(p: Path) -> bool:
    low = p.stem.strip().lower()
    if low in FOREIGN_STEMS:
        return True
    if PRIVATE_STEM_RE.search(low):
        return True
    if CALENDAR_STEM_RE.search(p.stem):
        return True
    return False


def _rel_str(p: Path, vault_root: Path) -> str:
    try:
        return str(p.relative_to(vault_root)).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")


def _discover_profile_notes(cfg, vindex: FullVaultIndex, max_depth: int = 4) -> tuple[list[Path], list[str]]:
    vault_root = cfg.vault_root
    daily_resolved = cfg.daily_dir.resolve() if hasattr(cfg, "daily_dir") and cfg.daily_dir else None

    found: list[Path] = []
    seen: set[Path] = set()
    skipped_candidates: list[str] = []
    q: deque[tuple[Path, int]] = deque()

    def in_daily(p: Path) -> bool:
        if not daily_resolved:
            return False
        try:
            p.resolve().relative_to(daily_resolved)
            return True
        except ValueError:
            return False

    def add_note(p: Path | None, depth: int, reason: str) -> None:
        if not p or not p.exists() or not p.is_file():
            return
        if _is_skipped_dir(p, vault_root) or in_daily(p):
            return
        rp = p.resolve()
        if rp in seen:
            return
        if _is_foreign_or_private(p):
            skipped_candidates.append(f"{_rel_str(p, vault_root)} (исключено: {reason} / чужой или приватный домен)")
            return
        seen.add(rp)
        found.append(p)
        if depth < max_depth:
            q.append((p, depth))

    # 1. рямые семенные заметки
    for st in SEED_STEMS:
        add_note(vindex.find_note(st), 0 if st.lower() == "мой дом" else 1, "якорь")

    # 2. бход всех файлов Vault на предмет явных строительных папок и имен (на случай несвязанных заметок)
    for md in sorted(vault_root.rglob("*.md")):
        if _is_skipped_dir(md, vault_root) or in_daily(md):
            continue
        rel_low = _rel_str(md, vault_root).lower()
        stem_low = md.stem.strip().lower()
        in_house_folder = any(k in rel_low.split("/")[:-1] for k in ("мой дом", "дом", "строительство", "тарасково", "стройка"))
        if stem_low in FOREIGN_STEMS or PRIVATE_STEM_RE.search(stem_low) or CALENDAR_STEM_RE.search(md.stem):
            continue
        if in_house_folder or (HOUSE_STEM_RE.search(md.stem) and not re.search(r"тренажерн|спортивн|кинозал|конференц|актов", stem_low)):
            add_note(md, 1, "имя/папка")

    # 3. BFS по вики-ссылкам от собранных заметок
    while q and len(found) < 250:
        cur, depth = q.popleft()
        try:
            raw = cur.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = AUTO_BLOCK_RE.sub("", body)
        in_fence = False
        for ln in body.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in WIKILINK_RE.finditer(ln):
                target = m.group(1).split("/")[-1].strip()
                if not target or CALENDAR_STEM_RE.search(target):
                    continue
                cand = vindex.find_note(target)
                if not cand or not cand.exists():
                    continue
                if cand.resolve() in seen or _is_skipped_dir(cand, vault_root) or in_daily(cand):
                    continue
                if _is_foreign_or_private(cand):
                    skipped_candidates.append(f"{_rel_str(cand, vault_root)} (ссылка из {cur.stem}, чужой/приватный)")
                    continue
                rel_low = _rel_str(cand, vault_root).lower()
                is_house_rel = (
                    cur.stem.strip().lower() == "мой дом"
                    or any(k in rel_low.split("/")[:-1] for k in ("мой дом", "дом", "строительство", "тарасково", "стройка"))
                    or (bool(HOUSE_STEM_RE.search(cand.stem)) and not re.search(r"тренажерн|спортивн|кинозал|конференц|актов", cand.stem.lower()))
                )
                if is_house_rel:
                    add_note(cand, depth + 1, f"ссылка из {cur.stem}")
                else:
                    skipped_candidates.append(f"{_rel_str(cand, vault_root)} (ссылка из {cur.stem}, вне темы)")

    found.sort(key=lambda p: (0 if p.stem.strip().lower() == "мой дом" else 1, _rel_str(p, vault_root).lower()))
    dedup_skipped = sorted(set(skipped_candidates))
    return found, dedup_skipped


def _extract_profile_note_body(p: Path) -> tuple[str, bool]:
    raw = p.read_text(encoding="utf-8-sig", errors="ignore")
    _, body = split_frontmatter(raw)
    had_gantt = bool(AUTO_BLOCK_RE.search(body))
    cleaned = AUTO_BLOCK_RE.sub("", body)
    cleaned = _clean_text(cleaned).strip()
    return cleaned, had_gantt


def _extract_daily_entries(cfg, vindex: FullVaultIndex, min_year: int) -> tuple[dict[int, list[tuple[date, str]]], int, int]:
    today = date.today()
    by_year: dict[int, list[tuple[date, str]]] = defaultdict(list)
    total_days_matched = 0
    total_lines_matched = 0

    for day, md_path in sorted(vindex.dated_notes.items()):
        if day.year < min_year or day > today or not md_path.exists():
            continue
        try:
            raw = md_path.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        body = _clean_text(AUTO_BLOCK_RE.sub("", body))
        lines = body.splitlines()

        kept_lines: list[str] = []
        seen_day: set[str] = set()
        in_fence = False
        skip_sec = False
        keep_child_indent: int | None = None

        for ln in lines:
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                keep_child_indent = None
                continue
            if in_fence:
                continue
            hm = HEADING_RE.match(ln)
            if hm:
                hl = hm.group(2).lower()
                skip_sec = any(k in hl for k in SKIP_SECTIONS)
                keep_child_indent = None
                continue
            if skip_sec or not ln.strip():
                if not ln.strip():
                    keep_child_indent = None
                continue

            ind = _indent_len(ln)
            if keep_child_indent is not None and ind > keep_child_indent:
                if not DIARY_HARD_EXCLUDE_RE.search(ln):
                    dk = norm_dedup_key(ln)
                    if dk and dk not in seen_day:
                        seen_day.add(dk)
                        kept_lines.append("  " + ln.strip())
                continue
            else:
                keep_child_indent = None

            if not HOUSE_DIARY_RE.search(ln):
                continue
            if DIARY_HARD_EXCLUDE_RE.search(ln):
                continue

            dk = norm_dedup_key(ln)
            if dk and dk in seen_day:
                continue
            if dk:
                seen_day.add(dk)
            kept_lines.append(ln.strip())
            keep_child_indent = ind

        if kept_lines:
            total_days_matched += 1
            total_lines_matched += len(kept_lines)
            block_txt = "\n".join(f"  {kl}" for kl in kept_lines)
            by_year[day.year].append((day, block_txt))

    return by_year, total_days_matched, total_lines_matched


def build_export_markdown(cfg, vindex: FullVaultIndex, min_year: int = MIN_YEAR) -> tuple[str, dict]:
    now_dt = datetime.now()
    now_str = now_dt.strftime("%d.%m.%Y %H:%M")
    vault_root = cfg.vault_root

    profile_notes, skipped_cands = _discover_profile_notes(cfg, vindex, max_depth=4)
    daily_by_year, matched_days, matched_lines = _extract_daily_entries(cfg, vindex, min_year=min_year)

    lines: list[str] = [
        "---",
        "type: house-raw-export",
        f"date: {now_dt.strftime('%d.%m.%Y')}",
        f"time: {now_dt.strftime('%H:%M')}",
        f"min_year: {min_year}",
        f"profile_notes_count: {len(profile_notes)}",
        f"diary_days_count: {matched_days}",
        "---",
        "",
        f"# олная выгрузка данных по строительству дома ({now_str})",
        "",
        "## Сводка выгрузки",
        f"– хранилище: {vault_root}",
        f"– период дневников: {min_year} - {date.today().strftime('%d.%m.%Y')}",
        f"– профильных заметок выгружено целиком: {len(profile_notes)}",
        f"– дат из дневников с упоминаниями строительства: {matched_days} (строк: {matched_lines})",
        f"– пропущено нецелевых/приватных ссылок: {len(skipped_cands)}",
        "– примечание: старые автоблоки диаграммы анта (`HOUSE_GANTT_START..END`) вырезаны, пароли и токены замаскированы",
        "",
        "### азбивка дневниковых записей по годам",
    ]

    for yr in sorted(daily_by_year.keys()):
        cnt_d = len(daily_by_year[yr])
        lines.append(f"– {yr} год: {cnt_d} дат")
    if not daily_by_year:
        lines.append("– дневниковых записей по строительству не найдено")

    lines.extend(["", "### еестр выгруженных профильных заметок"])
    for p in profile_notes:
        st = p.stat()
        mt = datetime.fromtimestamp(st.st_mtime).strftime("%d.%m.%Y")
        kb = max(1, round(st.st_size / 1024))
        lines.append(f"– {_rel_str(p, vault_root)} ({kb} , изменена {mt})")

    lines.extend(["", "---", "", "## аздел 1. рофильные заметки по дому (полный текст)"])
    for p in profile_notes:
        rel = _rel_str(p, vault_root)
        body_clean, had_gantt = _extract_profile_note_body(p)
        note_tag = " [старый автоблок анта удален]" if had_gantt else ""
        lines.extend(["", f"### айл: {rel}{note_tag}"])
        if body_clean:
            lines.append(body_clean)
        else:
            lines.append("– (заметка пуста или содержала только старый автоблок анта)")

    lines.extend(["", "---", "", "## аздел 2. ыдержки из дневников (по годам, хронологически)"])
    for yr in sorted(daily_by_year.keys()):
        lines.extend(["", f"### {yr} год"])
        for day, block_txt in daily_by_year[yr]:
            lines.append(f"#### {day.strftime(cfg.date_format)}")
            lines.append(block_txt)

    if skipped_cands:
        lines.extend(["", "---", "", "## аздел 3. онтрольный список пропущенных ссылок и файлов (проверьте, не выпало ли важное)"])
        for sc in skipped_cands[:120]:
            lines.append(f"– {sc}")
        if len(skipped_cands) > 120:
            lines.append(f"– ... и еще {len(skipped_cands) - 120}")

    full_md = "\n".join(lines).rstrip() + "\n"
    stats = {
        "profile_notes": len(profile_notes),
        "matched_days": matched_days,
        "matched_lines": matched_lines,
        "skipped_count": len(skipped_cands),
        "years": {yr: len(v) for yr, v in sorted(daily_by_year.items())},
        "bytes": len(full_md.encode("utf-8")),
        "lines": len(full_md.splitlines()),
        "est_tokens": max(1, int(len(full_md) / 3.5)),
    }
    return full_md, stats


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="олная детерминированная выгрузка всех данных по строительству дома в один .md файл")
    ap.add_argument("--since-year", type=int, default=MIN_YEAR, help="ачальный год дневников (по умолчанию 2020)")
    ap.add_argument("--out", default="", help="льтернативный путь выходного .md файла")
    args = ap.parse_args()

    out_path = Path(args.out) if args.out else OUT_PATH
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        md_text, stats = build_export_markdown(cfg, vindex, min_year=args.since_year)
        atomic_write_text(out_path, md_text)

        kb = round(stats["bytes"] / 1024, 1)
        print("=== Ы ЫХ   Ш ===", flush=True)
        print(f"– файл: {out_path}", flush=True)
        print(f"– размер: {kb}  | строк: {stats['lines']} | ориентировочно токенов: ~{stats['est_tokens']}", flush=True)
        print(f"– профильных заметок: {stats['profile_notes']} | дат из дневников: {stats['matched_days']} (строк: {stats['matched_lines']})", flush=True)
        print(f"– по годам: {stats['years']}", flush=True)
        print(f"– пропущено нецелевых ссылок: {stats['skipped_count']}", flush=True)
        if stats["bytes"] > 600_000:
            print("– подсказка: файл крупный (>600 ), но для прикрепления к чату обычно подходит целиком.", flush=True)


if __name__ == "__main__":
    main()
from bricks.core_domain import get_blocked_write_stems as _get_blocked_write_stems_v79
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from lego_core import (
    CALENDAR_LINK_RE,
    MONTHS_RU,
    PASSWORD_FILE_RE,
    WIKILINK_RE,
    Config,
    DomainEntry,
    FullVaultIndex,
    _ru_stem_sig,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    log,
    norm_dedup_key,
    norm_key,
    parse_note_date,
    split_frontmatter,
)

from bricks.savchuka_and_sanitizer import (
    format_savchuka_meters_block,
    insert_savchuka_flat_note,
    insert_savchuka_meters_block,
    is_savchuka_payment_text,
    is_unreadable_or_code_line,
    sanitize_human_text,
)

HUB_LINK_LINE_RE = re.compile(r"^\s*\[\[([^\]|]+)(?:\|[^\]]+)?\]\][а-яА-ЯёЁ.,;:!?]*\s*$")
DATE_ONLY_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
EMBED_RE = re.compile(r"!\[\[[^\]]+\]\]")
NON_ID_RE = re.compile(r"[^a-zа-я0-9]+")
SKIP_ROUTE_STEM_RE = re.compile(
    r"(?:^\d{2}\.\d{2}\.\d{4}\s*[-–\u2014]\s*Харада|^Анализ\s|^Неделя\s+с\s|^План\s+на\s|^Движение\s+финансов|^Подведение\s+итогов|^Контроль и отложенные задачи$|^Системные инструкции LEGO$|^Без названия$)",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class DomainRoute:
    route_id: str
    target_rel: str
    mode: str  # "year_month_tree" | "tree_hub" | "prepend" | "append"
    description: str
    hub_name: str = ""


def _make_child_id(stem: str) -> str:
    slug = NON_ID_RE.sub("_", norm_key(stem)).strip("_")
    return f"node_{slug}" if slug else ""


def parse_domain_routes(raw_lines: list[str]) -> list[DomainRoute]:
    routes: list[DomainRoute] = []
    valid_modes = {"year_month_tree", "tree_hub", "prepend", "append"}
    for line in raw_lines or []:
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        rid = parts[0].strip().lower()
        target = parts[1].strip()
        if len(parts) >= 4 and parts[2].lower() in valid_modes:
            mode = parts[2].lower()
            desc = " | ".join(parts[3:]).strip()
        else:
            mode = "year_month_tree"
            desc = " | ".join(parts[2:]).strip()
        if rid and target:
            routes.append(DomainRoute(route_id=rid, target_rel=target, mode=mode, description=desc))
    return routes


def resolve_route_path(cfg: Config, vindex: FullVaultIndex, target_rel: str) -> Path | None:
    rel_norm = target_rel.replace("/", "\\").strip()
    direct = cfg.vault_root / rel_norm
    if direct.exists() and direct.is_file():
        return direct
    found = vindex.find_note(Path(rel_norm).stem)
    if found and found.exists():
        return found
    return None


def _is_eligible_domain_note(md: Path, cfg: Config, vindex: FullVaultIndex) -> bool:
    stem = md.stem.strip()
    if not stem or len(stem) > 70:
        return False
    # BLOCKED_DUP_STORAGES_V54: запрещаем автороутинг в справочники и упраздненные дубли
    # BLOCKED_DUP_STORAGES_V55: автороутинг запрещен во все упраздненные дубли и справочники
    if stem.strip().lower() in _get_blocked_write_stems_v79() or PASSWORD_FILE_RE.search(stem) or CALENDAR_LINK_RE.match(stem) or SKIP_ROUTE_STEM_RE.search(stem):
        return False
    if norm_key(stem) in vindex.blacklist:
        return False
    rel_parts = [p.lower() for p in md.relative_to(cfg.vault_root).parts[:-1]]
    if any(p in ("харада", "промпты", "шаблоны") for p in rel_parts):
        return False
    return True


@dataclass
class FullRouteGraph:
    all_routes: dict[str, DomainRoute]
    route_by_path: dict[Path, DomainRoute]
    neighbors: dict[str, set[str]]  # двунаправленный граф outlinks + inlinks по route_id
    stem_tokens: dict[str, set[str]]
    mtime_by_id: dict[str, float]


def build_full_route_graph(cfg: Config, vindex: FullVaultIndex, base_routes: list[DomainRoute]) -> FullRouteGraph:
    """Строит полный двунаправленный граф маршрутов (outlinks + inlinks) по ВСЕМ 21 каталогам Vault."""
    all_routes: dict[str, DomainRoute] = {}
    route_by_path: dict[Path, DomainRoute] = {}
    mtime_by_id: dict[str, float] = {}
    stem_tokens: dict[str, set[str]] = {}

    def register(route: DomainRoute, resolved: Path, mtime: float) -> str:
        r_res = resolved.resolve()
        if r_res in route_by_path:
            return route_by_path[r_res].route_id
        rid = route.route_id
        if rid in all_routes:
            rid = f"{rid}_{len(all_routes)}"
            route = DomainRoute(rid, route.target_rel, route.mode, route.description, route.hub_name)
        all_routes[rid] = route
        route_by_path[r_res] = route
        mtime_by_id[rid] = mtime
        rel_str = str(resolved.relative_to(cfg.vault_root))
        toks = {st for st in _ru_stem_sig(f"{resolved.stem} {resolved.parent.name} {route.description}") if len(st) >= 3}
        stem_tokens[rid] = toks
        return rid

    # 1. Явные маршруты и хабы из раздела 9 промптов (приоритетные route_id)
    for r in base_routes:
        rp = resolve_route_path(cfg, vindex, r.target_rel)
        if not rp:
            continue
        eff_mode = r.mode if r.mode in ("year_month_tree", "prepend", "append") else "year_month_tree"
        hub_nm = rp.stem if r.mode == "tree_hub" else r.hub_name
        register(DomainRoute(r.route_id, str(rp.relative_to(cfg.vault_root)), eff_mode, r.description, hub_nm), rp, rp.stat().st_mtime)

    # 2. Все остальные профильные заметки по ВСЕМ каталогам и подкаталогам Vault (без лимита 200!)
    for mtime, md in vindex.regular_notes:
        if not _is_eligible_domain_note(md, cfg, vindex):
            continue
        if md.resolve() in route_by_path:
            continue
        cid = _make_child_id(md.stem)
        if not cid:
            continue
        rel = str(md.relative_to(cfg.vault_root))
        parent_lbl = str(md.parent.relative_to(cfg.vault_root))
        desc = f"каталог [{parent_lbl}] -> {md.stem}" if parent_lbl != "." else f"заметка [{md.stem}]"
        register(DomainRoute(cid, rel, "year_month_tree", desc, parent_lbl), md, mtime)

    # 3. Полный двунаправленный граф (outlinks + inlinks) между всеми узлами
    neighbors: dict[str, set[str]] = defaultdict(set)
    for r_res, route in route_by_path.items():
        try:
            raw = r_res.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        body = EMBED_RE.sub("", split_frontmatter(raw)[1])
        src_id = route.route_id
        for m in WIKILINK_RE.finditer(body):
            t_raw = m.group(1).split("/")[-1].strip()
            if not t_raw or CALENDAR_LINK_RE.match(t_raw) or PASSWORD_FILE_RE.search(t_raw):
                continue
            tp = vindex.find_note(t_raw)
            if tp and tp.resolve() in route_by_path:
                dst_id = route_by_path[tp.resolve()].route_id
                if dst_id != src_id:
                    neighbors[src_id].add(dst_id)
                    neighbors[dst_id].add(src_id)

    return FullRouteGraph(
        all_routes=all_routes,
        route_by_path=route_by_path,
        neighbors=neighbors,
        stem_tokens=stem_tokens,
        mtime_by_id=mtime_by_id,
    )


def expand_domain_routes(cfg: Config, vindex: FullVaultIndex, base_routes: list[DomainRoute]) -> list[DomainRoute]:
    """Возвращает полный список всех доступных профильных маршрутов Vault (обратная совместимость)."""
    graph = build_full_route_graph(cfg, vindex, base_routes)
    return list(graph.all_routes.values())


def select_routes_for_context(
    cfg: Config,
    vindex: FullVaultIndex,
    base_routes: list[DomainRoute],
    hint_text: str = "",
    max_routes: int = 55,
) -> tuple[list[DomainRoute], list[DomainRoute]]:
    """Динамически подбирает top-N релевантных маршрутов по ВСЕМ 21 каталогам (outlinks + inlinks + папки).
    Возвращает (prompt_routes_for_llm, all_valid_routes_for_execution)."""
    graph = build_full_route_graph(cfg, vindex, base_routes)
    all_list = list(graph.all_routes.values())
    q_stems = {st for st in _ru_stem_sig(hint_text or "") if len(st) >= 3}

    # Якорные приоритетные маршруты всегда в промпте
    core_ids: list[str] = []
    for r in base_routes:
        rp = resolve_route_path(cfg, vindex, r.target_rel)
        if rp and rp.resolve() in graph.route_by_path:
            rid = graph.route_by_path[rp.resolve()].route_id
            if rid not in core_ids:
                core_ids.append(rid)

    scores: dict[str, float] = defaultdict(float)
    for rid in core_ids:
        scores[rid] += 10.0

    # 1. Прямое лексическое совпадение по всем заметкам и подкаталогам
    direct_hits: list[str] = []
    if q_stems:
        for rid, r_toks in graph.stem_tokens.items():
            common = q_stems & r_toks
            if common:
                route = graph.all_routes[rid]
                stem_only = {st for st in _ru_stem_sig(Path(route.target_rel).stem) if len(st) >= 3}
                title_hits = len(q_stems & stem_only)
                sc = len(common) * 2.5 + title_hits * 5.0
                if stem_only and stem_only.issubset(q_stems):
                    sc += 12.0
                scores[rid] += sc
                if title_hits > 0:
                    direct_hits.append(rid)

    # 2. Двунаправленное раскрытие соседей (outlinks + inlinks) для всех сработавших хабов и заметок!
    for rid in direct_hits:
        parent_sc = scores[rid]
        for nb_id in graph.neighbors.get(rid, ()):
            nb_bonus = min(6.0, parent_sc * 0.45)
            scores[nb_id] += nb_bonus

    # Сортируем по score + свежести mtime
    ranked_ids = sorted(
        scores.keys(),
        key=lambda rid: (scores[rid], graph.mtime_by_id.get(rid, 0.0)),
        reverse=True,
    )
    selected_ids: list[str] = []
    # GUARDED_MAX_ROUTES_V1: гарантируем минимум 15 слотов под динамические заметки сверх core_ids
    max_routes = min(max_routes, max(35, len(core_ids) + 15))
    for rid in core_ids + ranked_ids:
        if rid in graph.all_routes and rid not in selected_ids:
            selected_ids.append(rid)
        if len(selected_ids) >= max_routes:
            break

    # Если текст короткий и мест еще много, добираем свежими дочерними ветками ключевых хабов
    if len(selected_ids) < max_routes:
        for cid in core_ids:
            for nb_id in sorted(graph.neighbors.get(cid, ()), key=lambda x: graph.mtime_by_id.get(x, 0.0), reverse=True)[:10]:
                if nb_id not in selected_ids:
                    selected_ids.append(nb_id)
                if len(selected_ids) >= max_routes:
                    break

    # STRICT_MAX_ROUTES_CAP_V1: дедупликация и жесткое соблюдение лимита max_routes (без перелета во вложенном цикле)
    selected_ids = list(dict.fromkeys(selected_ids))[:max_routes]
    prompt_routes = [graph.all_routes[rid] for rid in selected_ids]
    return prompt_routes, all_list


# STRICT_DOMAIN_PURITY_V2: универсальная чистота ВСЕХ вкладок (динамический формат каждого маршрута, запрет Кайдзен/SDCA, фикс захвата ссылок из истории хабов)
KAIZEN_LEAK_RE = re.compile(
    r"(?:сдвиг\s*\+1%|гэмба|потери\s*(?:\([^)]*(?:муда|мура|мури)[^)]*\)|(?:муда|мура|мури)(?:\s*/\s*(?:муда|мура|мури))*)|"
    r"пока-ёк[эе]|5\s*почему|первопричина\s*\(5|вектор к целям|(?:^|\b)(?:\[\[)?стандарт(?:\|[^\]]+)?(?:\]\])?\s*\(sdca\)|\(sdca\))",
    flags=re.IGNORECASE,
)
PURE_FUEL_REFILL_RE = re.compile(
    r"(?:заправк\w*|заправил\w*|\bазс\b|\bаи-?9[258]\b|g-drive|95-?го\s+бенз|в\s+бак\s+вошл\w*|невошедш\w*\s+бенз|заказывал\s+\d+\s*л\b)",
    flags=re.IGNORECASE,
)
NON_FUEL_CAR_WORK_RE = re.compile(
    r"(?:масл\w*|антифриз\w*|тормозн\w*|омывател\w*|автосервис\w*|шистов\w*|замен\w*|ремонт\w*|стойк\w*|подвеск\w*|мойк\w*|вымыт\w*|коррози\w*|расход\s+\d+(?:[.,]\d+)?\s*л/100)",
    flags=re.IGNORECASE,
)
NON_CAR_CONTEXT_RE = re.compile(
    r"\b(?:шуруповерт\w*|дрел\w*|перфоратор\w*|болгарк\w*|пила|пилы|фрезер\w*|йогурт\w*|обед\w*|pro-аккаунт\w*|подписк\w*\s+google|ягод\w*\s+годжи|пазух\w*|кашл\w*|ассистент\w*)\b",
    flags=re.IGNORECASE,
)
EXPLICIT_CAR_CUE_RE = re.compile(
    r"\b(?:форд|focus|пробег\w*|запас\s+хода|автозапуск\w*|спидометр\w*|кузов\w*|подвеск\w*|тормоз\w*|шистов\w*|автомойк\w*|капот\w*|бампер\w*|глушител\w*|мкпп|двс|грм|переобу\w*|резин\w*|колес\w*|стойк\w*|масл\w*)\b",
    flags=re.IGNORECASE,
)
CAR_DOMAIN_STEMS = {"машин", "автосервис", "требуется сделать в машине", "обслуживание машины", "аккумулятор"}
PUSHUP_COUNT_RE = re.compile(
    r"(?:\b(\d{1,3})\s*(?:раз(?:а)?\b)?\s*(?:\[\[Отжимание\|)?отжиман\w*(?:\]\])?|отжиман\w*\s*[:\-–]?\s*(\d{1,3})\b|\b(\d{1,3})\s*раз(?:а)?\b)",
    flags=re.IGNORECASE,
)
SAMPLE_DATED_LINE_RE = re.compile(r"^\s*(?:[-*•–]\s*)?(?:\[\[(\d{2}\.\d{2}\.\d{4})\]\]|(\d{2}\.\d{2}\.\d{4}))\s*(?:(?:[-–]\s+|: ?))?(.+)$")
KAIZEN_ALLOWED_STEMS = {"кайдзен-час", "кайдзен", "системные инструкции lego"}


def _is_pure_fuel_refill(text: str) -> bool:
    return bool(PURE_FUEL_REFILL_RE.search(text or '')) and not bool(NON_FUEL_CAR_WORK_RE.search(text or ''))


def _extract_route_format_sample(note_path: Path | None, max_len: int = 88) -> str:
    """Универсально извлекает 1 реальный чистый образец записи из ЛЮБОЙ целевой заметки."""
    if not note_path or not note_path.exists():
        return ""
    try:
        _, body = split_frontmatter(note_path.read_text(encoding="utf-8-sig", errors="ignore"))
    except OSError:
        return ""
    lines = body.splitlines()
    probe = lines[:45] + (lines[-20:] if len(lines) > 45 else [])
    for ln in probe:
        m = SAMPLE_DATED_LINE_RE.match(ln)
        if not m:
            continue
        txt = m.group(3).strip()
        if not txt or len(txt) < 4 or KAIZEN_LEAK_RE.search(txt):
            continue
        plain = WIKILINK_RE.sub(lambda mm: mm.group(2) or mm.group(1), txt)
        plain = re.sub(r"\s+", " ", plain).strip()
        if len(plain) > max_len:
            plain = plain[: max_len - 3].rstrip() + "..."
        return plain
    return ""


def _strip_redundant_note_prefix(target_stem: str, text: str) -> str:
    """Универсально удаляет дублирующий префикс имени самой вкладки ([[X]]: ... или X: ...) для ЛЮБОЙ заметки."""
    s = (text or '').strip()
    st = (target_stem or '').strip()
    if not s or not st:
        return s
    m = re.match(r"^(?:\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|([А-Яа-яЁёA-Za-z0-9 _-]{2,40}))\s*:\s*(.+)$", s)
    if not m:
        return s
    pref_target = (m.group(1) or '').strip()
    pref_disp = (m.group(2) or m.group(3) or pref_target).strip()
    rest = m.group(4).strip()
    if not rest:
        return s
    st_low = st.lower()
    st_sig = set(_ru_stem_sig(st))
    p_low = pref_disp.lower()
    pt_low = pref_target.lower().split('/')[-1]
    is_same = (p_low == st_low) or (pt_low == st_low)
    if not is_same and st_sig:
        p_sig = set(_ru_stem_sig(pref_disp))
        if p_sig and p_sig == st_sig:
            is_same = True
    if not is_same and st_low == 'машин' and p_low in ('машина', 'автомобиль', 'авто'):
        is_same = True
    if not is_same and st_low == 'бенз' and p_low in ('бензин', 'заправка', 'топливо'):
        is_same = True
    return rest if is_same else s


def _normalize_entry_for_target(target_stem: str, text: str) -> str:
    s = _strip_redundant_note_prefix(target_stem, text)
    st = (target_stem or '').strip().lower()
    if st == 'отжимание':
        low = s.lower()
        has_ritual_noise = any(k in low for k in ('ритуал', 'воды', 'душ', 'годжи', 'встряск', 'телефон', 'зарядк', 'выезд'))
        m = PUSHUP_COUNT_RE.search(s)
        if m and (has_ritual_noise or len(s) > 45):
            cnt = m.group(1) or m.group(2) or m.group(3)
            if cnt:
                return f'{cnt} раз, простое выполнение'
    return s

def format_domain_routes_for_prompt(cfg: Config, vindex: FullVaultIndex, routes: list[DomainRoute]) -> str:
    if not routes:
        return ""
    lines: list[str] = []
    for r in routes:
        rp = resolve_route_path(cfg, vindex, r.target_rel)
        sample = _extract_route_format_sample(rp, max_len=88)
        fmt_part = f" | формат: '{sample}'" if sample else ""
        lines.append(f'- route_id="{r.route_id}" -> {r.target_rel} ({r.description}){fmt_part}')
    return (
        "### Маршруты записи фактов в профильные и дочерние заметки (domain_entries, древовидный режим Год -> Месяц -> [[дд.мм.гггг]]):\n"
        "УНИВЕРСАЛЬНОЕ ПРАВИЛО ЧИСТОТЫ ВСЕХ ВКЛАДОК: в КАЖДУЮ вкладку записывай СТРОГО ТОЛЬКО узкий факт, ради которого она создана, строго в её действующем формате (см. поле формат у каждого маршрута).\n"
        "Если одно сообщение содержит несколько разных тем (например, утренний ритуал + отжимания + выезд на машине + покупка) - создавай ОТДЕЛЬНЫЙ атомарный DomainEntry для каждой темы без чужих подробностей.\n"
        "КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО в domain_entries: (1) копировать Кайдзен-выводы (Сдвиг +1%, Гэмба, Потери Муда/Мура/Мури, Пока-ёкэ, 5 Почему, SDCA) - им место ТОЛЬКО в Вектор к целям / Ключевые инсайты дневника; (2) ставить префикс названия самой вкладки в начале текста; (3) смешивать заправки (ТОЛЬКО node_бенз / Бенз.md) с общей историей авто (hub_car / машин.md) или бытовыми делами (аккумулятор шуруповерта, обед, подписки).\n"
        "Передавай строго целевой факт без даты в начале:\n"
        + "\n".join(lines)
    )

def _is_leading_hub_link(line: str) -> bool:
    m = HUB_LINK_LINE_RE.match(line)
    if not m:
        return False
    inner = m.group(1).strip()
    return not bool(DATE_ONLY_RE.match(inner))


# UNIFIED_STORAGE_ENGINE_LINK_V2: единый модуль сортировки и эталонных форматов для ВСЕХ хранилищ (0 запросов Gemini)
def _insert_year_month_tree(body: str, day: date, day_str: str, polished: str) -> str:
    from bricks.unified_storage import insert_year_month_tree_smart
    return insert_year_month_tree_smart(body, day, day_str, polished)

def _is_already_recorded(body: str, day_str: str, polished: str) -> bool:
    from bricks.unified_storage import is_duplicate_in_storage
    return is_duplicate_in_storage(body, day_str, polished)

FLAT_DATE_PREPEND_RE = re.compile(r"^\[\[\d{2}\.\d{2}\.\d{4}\]\]\s*-\s*")


def _find_matching_child_targets(cfg: Config, vindex: FullVaultIndex, parent_path: Path, details: str) -> list[Path]:
    """Ищет дочерние заметки ТОЛЬКО среди верхних навигационных хаб-ссылок (до первого года/даты/заголовка),
    НЕ сканируя многолетнюю историю файла (иначе [[ПЗГО]]/[[Тарасково]] в теле машин.md угоняют пробег из машин.md)."""
    if not parent_path.exists():
        return []
    d_stems = {st for st in _ru_stem_sig(details) if len(st) >= 4}
    if not d_stems:
        return []
    raw_hub = split_frontmatter(parent_path.read_text(encoding="utf-8-sig", errors="ignore"))[1]
    nav_lines: list[str] = []
    for ln in raw_hub.splitlines()[:35]:
        st = ln.strip()
        if not st:
            continue
        if re.match(r"^20\d{2}\s*$", st) or FLAT_DATE_PREPEND_RE.match(st) or SAMPLE_DATED_LINE_RE.match(st) or st.startswith("#"):
            break
        if _is_leading_hub_link(ln) or re.match(r'^[-*•–]\s*\[\[[^\]]+\]\]\s*$', st):
            nav_lines.append(ln)
        elif nav_lines:
            break
    if not nav_lines:
        return []
    candidates: list[Path] = []
    seen_res: set[Path] = {parent_path.resolve()}
    for m in WIKILINK_RE.finditer("\n".join(nav_lines)):
        t_raw = m.group(1).split("/")[-1].strip()
        if not t_raw or CALENDAR_LINK_RE.match(t_raw) or PASSWORD_FILE_RE.search(t_raw):
            continue
        cp = vindex.find_note(t_raw)
        if not cp or not cp.exists() or cp.resolve() in seen_res:
            continue
        c_stems = {st for st in _ru_stem_sig(cp.stem) if len(st) >= 4}
        if c_stems and c_stems.issubset(d_stems):
            seen_res.add(cp.resolve())
            candidates.append(cp)
    return candidates

def _write_domain_entry_to_file(target_path: Path, mode: str, eff_day: date, eff_day_str: str, polished: str) -> bool:
    from bricks.unified_storage import write_to_storage
    return write_to_storage(target_path, eff_day, eff_day_str, polished, preferred_mode=mode, backup_tag="domain")

def apply_domain_entries(
    cfg: Config,
    vindex: FullVaultIndex,
    day: date,
    routes: list[DomainRoute],
    entries: list[DomainEntry],
    linker=None,
    proper_nouns: set[str] | None = None,
) -> list[str]:
    if not cfg.enable_domain_router or not routes or not entries:
        return []
    route_map = {r.route_id: r for r in routes}
    day_str = day.strftime(cfg.date_format)
    updated_summary: list[str] = []

    today_cap = date.today()
    for ent in entries:
        rid = (ent.route_id or "").strip().lower()
        eff_day = day
        raw_ed = (getattr(ent, "entry_date", "") or "").strip()
        if raw_ed:
            parsed_ed = parse_note_date(raw_ed, cfg.date_format)
            if parsed_ed is not None and parsed_ed <= today_cap:
                eff_day = parsed_ed
        eff_day_str = eff_day.strftime(cfg.date_format)
        route = route_map.get(rid) or route_map.get(_make_child_id(rid))
        if not route:
            continue
        raw_details = (ent.details or "").strip()
        if not raw_details:
            continue
        target_path = resolve_route_path(cfg, vindex, route.target_rel)
        if not target_path or not target_path.exists():
            log.warning("Профильный файл маршрута '%s' не найден: %s", rid, route.target_rel)
            continue

        cleaned = clean_typography(raw_details)
        linked = linker.link_text(cleaned) if linker is not None else cleaned
        polished = enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)
        if re.match(r"^\s*(?:[-*•–]\s*)?\[[ xX/\-]\]\s*", str(ent.details or "")):
            continue
        polished = sanitize_human_text(re.sub(rf"^(?:\[\[{re.escape(eff_day_str)}\]\]|{re.escape(eff_day_str)})\s*[-–:]?\s*", "", polished).strip())
        if not polished or is_unreadable_or_code_line(polished):
            continue
        if target_path.stem.strip().lower() not in KAIZEN_ALLOWED_STEMS and KAIZEN_LEAK_RE.search(polished):
            log.info("[DOMAIN_PURITY] Отброшен Кайдзен/SDCA-вывод для %s: %s", target_path.stem, polished[:90])
            continue
        if target_path.stem.strip().lower() == "савчука" and not format_savchuka_meters_block(eff_day_str, polished):
            if is_savchuka_payment_text(polished):
                pay_path = vindex.find_note("Коммунальные платежи")
                if pay_path and pay_path.exists():
                    target_path = pay_path
        if target_path.stem.strip().lower() == "машин" and _is_pure_fuel_refill(polished):
            benz_path = vindex.find_note("Бенз")
            if benz_path and benz_path.exists():
                target_path = benz_path
        # Дочернее перенаправление разрешено ТОЛЬКО для явных hub_* и ТОЛЬКО для однотемных коротких фактов (без веерного копирования смешанных абзацев!)
        _is_explicit_hub = route.route_id.startswith("hub_")
        _is_single_topic = (";" not in polished) and (len(polished) <= 125)
        child_targets = _find_matching_child_targets(cfg, vindex, target_path, polished) if (_is_explicit_hub and _is_single_topic) else []
        if len(child_targets) == 1:
            write_targets = [child_targets[0]]
        else:
            write_targets = [target_path]
        for wt in write_targets:
            wt_low = wt.stem.strip().lower()
            if wt_low not in KAIZEN_ALLOWED_STEMS and KAIZEN_LEAK_RE.search(polished):
                continue
            if wt_low in CAR_DOMAIN_STEMS and NON_CAR_CONTEXT_RE.search(polished) and not EXPLICIT_CAR_CUE_RE.search(polished):
                log.info("[DOMAIN_PURITY] Отброшен неавтомобильный факт для %s: %s", wt.stem, polished[:90])
                continue
            if wt_low == "машин" and _is_pure_fuel_refill(polished):
                benz_p = vindex.find_note("Бенз")
                if benz_p and benz_p.exists():
                    wt = benz_p
                    wt_low = wt.stem.strip().lower()
            final_text = _normalize_entry_for_target(wt.stem, polished)
            if not final_text or (wt_low not in KAIZEN_ALLOWED_STEMS and KAIZEN_LEAK_RE.search(final_text)):
                continue
            if _write_domain_entry_to_file(wt, route.mode, eff_day, eff_day_str, final_text):
                updated_summary.append(f"{wt.stem}: {final_text}")
                log.info("Профильная заметка обновлена (%s -> %s): %s", route.route_id, wt.name, final_text[:80])

    return updated_summary

# V83_CONSOLIDATED_ATOMIC_WRITE_DOMAIN
_BASE_ATOMIC_WRITE_DOMAIN = atomic_write_text


def atomic_write_text(path, content, *args, **kwargs):
    if isinstance(content, str):
        _tp = Path(path)
        if _tp.suffix.lower() == ".md":
            try:
                from bricks.date_line_merger import consolidate_same_date_lines
                content, _ = consolidate_same_date_lines(content, stem=_tp.stem)
            except Exception:
                pass
            try:
                import json as _j56
                from bricks.vault_link_canon import VaultCanonicalLinker
                _cp = Path(__file__).resolve().parent.parent / "handoff" / "vault_link_canon.json"
                if _cp.exists():
                    _lk = VaultCanonicalLinker(_j56.loads(_cp.read_text(encoding="utf-8-sig")))
                    content, _, _ = _lk.link_markdown_document(content, current_stem=_tp.stem)
            except Exception:
                pass
    return _BASE_ATOMIC_WRITE_DOMAIN(path, content, *args, **kwargs)

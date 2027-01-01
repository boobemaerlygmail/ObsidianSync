import re
from datetime import date
from pathlib import Path

from lego_core import DAYS_RU, FENCE, Config, atomic_write_text, backup_file, log

HARADA_TASK_RE = re.compile(r"^(\s*[-*]\s+)\[([ xX-])\](\s*.*)$")
HARADA_TEMPLATE_REL = Path("Шаблоны") / "harada-square-checklist.md"


def find_harada_path(cfg: Config, day: date) -> Path | None:
    d_str = day.strftime(cfg.date_format)
    return next(
        (p for p in (cfg.harada_dir / f"{d_str} - Харада.md", cfg.harada_dir / f"{d_str} \u2014 Харада.md") if p.exists()),
        None,
    )


def render_harada_template(cfg: Config, day: date) -> str:
    tpl_path = cfg.vault_root / HARADA_TEMPLATE_REL
    if not tpl_path.exists():
        return ""
    day_iso = day.isoformat()
    day_str = day.strftime(cfg.date_format)
    day_ru = DAYS_RU[day.weekday()]
    is_sat, is_sun = day.weekday() == 5, day.weekday() == 6

    tpl = tpl_path.read_text(encoding="utf-8-sig", errors="ignore")
    tpl = (
        tpl.replace("{{date:YYYY-MM-DD}}", day_iso)
        .replace("{{date:DD.MM.YYYY}}", day_str)
        .replace("{{date:dddd}}", day_ru)
        .replace("{{date}}", day_iso)
    )
    if is_sat:
        tpl = re.sub(r"<!-- SATURDAY_START -->\n?|\n?<!-- SATURDAY_END -->", "", tpl)
    else:
        tpl = re.sub(r"\n*<!-- SATURDAY_START -->[\s\S]*?<!-- SATURDAY_END -->\n*", "\n", tpl)
    if is_sun:
        tpl = re.sub(r"<!-- SUNDAY_START -->\n?|\n?<!-- SUNDAY_END -->", "", tpl)
    else:
        tpl = re.sub(r"\n*<!-- SUNDAY_START -->[\s\S]*?<!-- SUNDAY_END -->\n*", "\n", tpl)
    return tpl.rstrip() + "\n"


def ensure_harada_note(cfg: Config, day: date) -> Path | None:
    existing = find_harada_path(cfg, day)
    if existing:
        return existing
    rendered = render_harada_template(cfg, day)
    if not rendered:
        return None
    cfg.harada_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.harada_dir / f"{day.strftime(cfg.date_format)} - Харада.md"
    atomic_write_text(target, rendered)
    log.info("Создан лист Квадрата Харады по шаблону: %s", target.name)
    return target


def parse_harada_tasks(text: str, day: date) -> tuple[int, int, list[dict]]:
    is_sat, is_sun = day.weekday() == 5, day.weekday() == 6
    sec, in_fence, total, done = "", False, 0, 0
    open_items: list[dict] = []
    for idx, line in enumerate(text.splitlines()):
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        hm = re.match(r"^#{1,6}\s+(.+)$", line)
        if hm:
            sec = hm.group(1).strip()
            continue
        tm = HARADA_TASK_RE.match(line)
        if not tm:
            continue
        if ("Суббот" in sec and not is_sat) or ("Воскрес" in sec and not is_sun):
            continue
        if not re.search(r"(^|\s)[1-8]\.\s|Суббот|Воскрес", sec):
            continue
        status = tm.group(2)
        body = tm.group(3).strip()
        if status == "-" or "Опционально" in body:
            continue
        total += 1
        if status in ("x", "X"):
            done += 1
        else:
            open_items.append({"line_idx": idx, "section": sec, "text": body})
    return done, total, open_items


def calc_harada_dei(cfg: Config, day: date) -> tuple[int, int, int] | None:
    path = find_harada_path(cfg, day)
    if not path:
        return None
    done, total, _ = parse_harada_tasks(path.read_text(encoding="utf-8-sig", errors="ignore"), day)
    return (done, total, round(done * 100 / total)) if total > 0 else None


def list_open_harada_items(cfg: Config, day: date) -> list[dict]:
    path = find_harada_path(cfg, day)
    text = path.read_text(encoding="utf-8-sig", errors="ignore") if path else render_harada_template(cfg, day)
    if not text:
        return []
    _, _, open_items = parse_harada_tasks(text, day)
    return open_items


def mark_harada_items_done(cfg: Config, day: date, line_indices: list[int]) -> list[str]:
    want = sorted(set(line_indices))
    if not want:
        return []
    path = ensure_harada_note(cfg, day)
    if not path or not path.exists():
        return []
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = text.splitlines()
    closed: list[str] = []
    for idx in want:
        if 0 <= idx < len(lines):
            m = HARADA_TASK_RE.match(lines[idx])
            if m and m.group(2) == " ":
                lines[idx] = f"{m.group(1)}[x]{m.group(3)}"
                closed.append(m.group(3).strip())
    if closed:
        backup_file(path, tag="harada_done")
        atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
        log.info("Квадрат Харады обновлен (%s): отмечено выполнено %d пунктов", path.name, len(closed))
    return closed

# V59_HARADA_AUTO_SYNC: автоматическое заполнение Квадрата Харады по фактам оператора
import re as _re_v59
from datetime import date as _date_v59

_NEGATION_RE_V59 = _re_v59.compile(
    r"\b(?:не\s+делал|не\s+сделал|не\s+успел|не\s+стал|пропустил|сорвал|забыл|без\s+разминки|без\s+зарядки|не\s+выполнил)\b",
    flags=_re_v59.IGNORECASE,
)

# Правила сопоставления 17 пунктов Харады с реальными фактами оператора в карточке дня
HARADA_MATCH_RULES_V59: list[tuple[str, list[str], list[str]]] = [
    ("утренний запуск", ["утренний запуск", "планк", "офп", "отжимани", "зарядк", "контрастный душ", "встряск"], []),
    ("дневная разминка", ["дневная разминка", "разминка шеи", "размял шею", "разминк", "суставов"], []),
    ("живое питание", ["проростк", "годжи", "заложил семена", "закладка семян", "живое питание"], []),
    ("0.0% алкоголя", ["без алкоголя", "0.0%", "чистый вечер", "ужин до 19", "финальный прием пищи до 19"], ["пиво", "вино", "водк", "коньяк", "виски", "выпил"]),
    ("утреннее совещание", ["утреннее совещание", "приоритеты дня", "сверка контроля"], []),
    ("вечернее совещание", ["вечернее совещание", "корректировка плана на завтра", "итоги дня"], []),
    ("r&d-слот", ["r&d", "ассистент", "obsidian", "телеграм-бот", "ии-агент", "скрипт", "fast_test_watcher", "допилил", "протестировал бота"], []),
    ("стратегический шаг роста", ["архитектор", "стратегический шаг", "приложение", "курс", "аналитическ", "упаковк", "пилот", "субсиди", "суд", "иск"], []),
    ("адаптивный шаг по ганту", ["гант", "веранд", "доск", "шлифовк", "печк", "подвал", "сруб", "мой дом", "тарасково", "смет", "фундамент"], []),
    ("финансовый порядок", ["финансовый учет", "пятёрочк", "пятерочк", "чек", "оплатил", "потратил", "купил", "расход", "доход", "руб."], []),
    ("вечерняя рефлексия", ["вечерняя рефлексия", "победа дня", "#причина/", "энергия"], []),
    ("контроль внимания", ["0 instagram", "без инстаграм", "без скроллинга", "контроль внимания"], []),
    ("вечернее замедление", ["вечернее замедление", "телефон в сторону", "проветрил", "душ перед сном"], []),
    ("отбой до 22:30", ["отбой до 22", "лег в 22", "лёг в 22", "лег до 22", "лёг до 22", "спать в 22"], []),
    ("08:15", ["08:15", "прием доклада", "принял доклад", "доклад дежурной смены", "утренний доклад"], []),
    ("бытовой минимум", ["стирк", "уборк", "пропылесос", "помыл посуд", "навел порядок", "прибрал"], []),
]


def _extract_operator_lines_from_day_v59(cfg, day: _date_v59) -> list[str]:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = day.strftime(fmt)
    cands = []
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir:
        cands.append(Path(daily_dir) / f"{d_str}.md")
    vroot = getattr(cfg, "vault_root", None)
    if vroot:
        cands.append(Path(vroot) / "Дневник" / f"{d_str}.md")
        cands.append(Path(vroot) / f"{d_str}.md")

    day_path = next((p for p in cands if p and p.exists()), None)
    if not day_path:
        return []

    raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
    lines_out: list[str] = []
    in_code = False
    skip_section = False
    for ln in raw.splitlines():
        st = ln.strip()
        if st.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not st:
            continue
        if st.startswith("#"):
            low_h = st.lower()
            # Пропускаем блоки невыполненных и отложенных задач, чтобы не брать из них ложные совпадения
            skip_section = any(k in low_h for k in ("отложен", "невыполнен", "сводка изменений", "контрол"))
            continue
        if skip_section:
            continue
        # Игнорируем открытые чекбоксы `- [ ]` (они еще не выполнены)
        if _re_v59.match(r"^[ \t]*-\s*\[\s\]\s+", ln):
            continue
        lines_out.append(st)
    return lines_out


def auto_sync_harada_from_operator_data(cfg, day=None, extra_texts=None) -> dict:
    """Автоматически отмечает выполненные пункты Квадрата Харады строго на основании
    фактов, внесенных оператором за указанный день, и обновляет DEI в карточке дня."""
    target_day = day or _date_v59.today()

    def _finalize(res_dict: dict) -> dict:
        try:
            res_dict["daily_card_updated"] = update_daily_card_harada_dei(cfg, target_day, res_dict.get("dei"))
        except Exception:
            res_dict["daily_card_updated"] = False
        return res_dict

    hp = ensure_harada_note(cfg, target_day)
    if not hp or not hp.exists():
        return _finalize({"day": str(target_day), "marked": [], "dei": None})

    open_items = list_open_harada_items(cfg, target_day)
    if not open_items:
        dei = calc_harada_dei(cfg, target_day)
        return _finalize({"day": str(target_day), "marked": [], "dei": dei})

    fact_lines = _extract_operator_lines_from_day_v59(cfg, target_day)
    if extra_texts:
        fact_lines.extend([t for t in extra_texts if t and t.strip()])

    if not fact_lines:
        dei = calc_harada_dei(cfg, target_day)
        return _finalize({"day": str(target_day), "marked": [], "dei": dei})

    to_mark_indices: list[int] = []
    matched_log: list[str] = []

    for item in open_items:
        item_title = str(item.get("text") or item.get("title") or "").lower()
        line_idx = item.get("line_idx")
        if line_idx is None:
            continue

        for rule_key, pos_kws, forbid_kws in HARADA_MATCH_RULES_V59:
            if rule_key not in item_title:
                continue
            all_low = "\n".join(fact_lines).lower()
            if forbid_kws and any(fk in all_low for fk in forbid_kws):
                break
            hit_line = None
            for fl in fact_lines:
                fl_low = fl.lower()
                if _NEGATION_RE_V59.search(fl_low):
                    continue
                if any(kw in fl_low for kw in pos_kws):
                    hit_line = fl
                    break
            if hit_line:
                to_mark_indices.append(int(line_idx))
                matched_log.append(f"{rule_key} <- {hit_line[:75]}")
            break

    marked_titles = mark_harada_items_done(cfg, target_day, to_mark_indices) if to_mark_indices else []
    dei = calc_harada_dei(cfg, target_day)
    return _finalize({"day": str(target_day), "marked": marked_titles, "matches": matched_log, "dei": dei})

# V59B_HARADA_DAILY_SYNC: обновление DEI в карточке дня + ретроспективный проход по всем дням
from lego_core import atomic_write_text as _atomic_write_v59b, backup_file as _backup_v59b


def _find_day_card_v59b(cfg, day: _date_v59) -> Path | None:
    fmt = getattr(cfg, "date_format", "%d.%m.%Y")
    d_str = day.strftime(fmt)
    cands = []
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir:
        cands.append(Path(daily_dir) / f"{d_str}.md")
    vroot = getattr(cfg, "vault_root", None)
    if vroot:
        cands.append(Path(vroot) / "Дневник" / f"{d_str}.md")
        cands.append(Path(vroot) / f"{d_str}.md")
    return next((p for p in cands if p and p.exists()), None)


def update_daily_card_harada_dei(cfg, day: _date_v59, dei: tuple[int, int, int] | None) -> bool:
    """Обновляет показатели Харада DEI внутри самой карточки дня ДД.ММ.ГГГГ.md."""
    if not dei or dei[1] <= 0:
        return False
    done_c, total_c, pct = int(dei[0]), int(dei[1]), int(dei[2])
    left_c = max(0, total_c - done_c)

    day_path = _find_day_card_v59b(cfg, day)
    if not day_path or not day_path.exists():
        return False

    raw = day_path.read_text(encoding="utf-8-sig", errors="ignore")
    updated = raw

    # 1. Строка в «Сводке изменений за день»: `Харада DEI: 6% (1/17)`
    updated = _re_v59.sub(
        r"(Харада\s+DEI:\s*)\d+%\s*\(\d+/\d+\)",
        rf"\g<1>{pct}% ({done_c}/{total_c})",
        updated,
    )
    # 2. Строка в «Невыполненных задачах дня»: `Квадрат Харады: не выполнено 16 из 17 (DEI: 6%)`
    updated = _re_v59.sub(
        r"(Квадрат\s+Харады(?:\]\])?:\s*не\s+выполнено\s+)\d+\s+из\s+\d+\s*\(DEI:\s*\d+%\)",
        rf"\g<1>{left_c} из {total_c} (DEI: {pct}%)",
        updated,
    )

    if updated != raw:
        _backup_v59b(day_path, tag="v59b_harada_dei")
        _atomic_write_v59b(day_path, updated)
        return True
    return False







# V59C_BACKFILL_FIX: исправление импорта datetime и поиска папки Харады
from datetime import datetime as _dt_v59c


def backfill_all_past_harada_days(cfg) -> list[dict]:
    """Проходит по всем существующим файлам `ДД.ММ.ГГГГ - Харада.md` в хронологическом порядке."""
    dirs_to_scan: list[Path] = []
    sample_hp = find_harada_path(cfg, _date_v59.today())
    if sample_hp:
        dirs_to_scan.append(Path(sample_hp).parent)
    for attr in ("vault_root", "vault_path", "vault_dir", "obsidian_vault"):
        val = getattr(cfg, attr, None)
        if val and Path(val).exists():
            dirs_to_scan.append(Path(val))
    daily_dir = getattr(cfg, "daily_dir", None)
    if daily_dir and Path(daily_dir).parent.exists():
        dirs_to_scan.append(Path(daily_dir).parent)

    seen_files: set[Path] = set()
    found: list[tuple[_date_v59, Path]] = []
    rx = _re_v59.compile(r"^(\d{2}\.\d{2}\.\d{4})\s*-\s*Харада\.md$", flags=_re_v59.IGNORECASE)

    for root_d in dirs_to_scan:
        if not root_d.exists():
            continue
        for p in root_d.rglob("*Харада.md"):
            rp = p.resolve()
            if rp in seen_files:
                continue
            m = rx.match(p.name)
            if not m:
                continue
            try:
                dt = _dt_v59c.strptime(m.group(1), "%d.%m.%Y").date()
            except ValueError:
                continue
            seen_files.add(rp)
            found.append((dt, p))

    found.sort(key=lambda x: x[0])
    results: list[dict] = []
    for dt, _ in found:
        results.append(auto_sync_harada_from_operator_data(cfg, day=dt))
    return results

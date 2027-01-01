# REVIEW_FIN_PERIOD_HOOK_V1
import calendar
import re
from datetime import date, timedelta
from pathlib import Path

from pydantic import BaseModel, Field

from bricks.audio_ai import call_gemini_structured, create_gemini_client
from bricks.harada_sync import calc_harada_dei
from bricks.prompt_loader import PromptBundle
from bricks.entity_linker import EntityLinker
from lego_core import (
    FENCE,
    MONTHS_RU,
    WIKILINK_RE,
    Config,
    FullVaultIndex,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    lowercase_leading_word,
    log,
    norm_dedup_key,
    norm_key,
    redact_passwords_only,
    split_frontmatter,
    strip_code_blocks,
)

TASK_LINE_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[([ xX-])\]\s*(.*)$")
MONTHS_GEN_RU = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}


class ReviewTask(BaseModel):
    sphere: str = Field(description="Точная кликабельная вики-ссылка сферы или проекта из каталога Obsidian")
    steps: list[str] = Field(description="Список от 1 до 5 конкретных выполнимых шагов по этой сфере без '[ ]', со строчной буквы и со ссылками [[Имя|падеж]]")


class RichReviewOutput(BaseModel):
    executive_summary: str = Field(description="Короткая честная оценка периода от первого лица со ссылками [[Имя|падеж]]")
    goal_progress: list[str] = Field(description="Сдвиги к целям от первого лица; начинай каждый пункт с '[[Сфера]]: текст со строчной буквы' со ссылками и датами [[дд.мм.гггг]]")
    wins: list[str] = Field(description="Главные победы периода от первого лица со ссылками [[Имя|падеж]] и датами [[дд.мм.гггг]]")
    bottlenecks_and_distractions: list[str] = Field(description="Отвлечения от целей, потери фокуса и системные сбои от первого лица со ссылками [[Имя|падеж]]")
    focus_items: list[str] = Field(description="Конкретные варианты фокусировки (3-5 пунктов); начинай каждый пункт с '[[Сфера]]: текст со строчной буквы'")
    kaizen_standards: list[str] = Field(default_factory=list, description="3-5 конкретных Кайдзен-стандартов (SDCA) и барьеров Пока-ёкэ против выявленных потерь Муда/Мура/Мури на следующий период; начинай каждый пункт с '[[Сфера]]: текст со строчной буквы'")
    current_week_actions: list[ReviewTask] = Field(description="Корректировка плана на текущую незавершенную неделю (заполняй ТОЛЬКО при анализе месяца в середине месяца, иначе пустой список)")
    next_period_actions: list[ReviewTask] = Field(description="Корректировка плана на следующий период (сгруппировано по сферам, с подзадачами в steps)")


def count_md_tasks(text: str) -> tuple[int, int]:
    done, opened, in_fence = 0, 0, False
    for line in text.splitlines():
        if line.lstrip().startswith(FENCE):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        tm = TASK_LINE_RE.match(line)
        if tm:
            if tm.group(1) in ("x", "X"):
                done += 1
            elif tm.group(1) == " ":
                opened += 1
    return done, opened


def _read_clean(path: Path | None, limit: int = 4500) -> str:
    if not path or not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    return redact_passwords_only(strip_code_blocks(split_frontmatter(raw)[1]))[:limit]


def _ensure_backlink(plan_path: Path | None, analysis_name: str) -> None:
    if not plan_path or not plan_path.exists():
        return
    raw = plan_path.read_text(encoding="utf-8-sig", errors="ignore")
    if f"[[{analysis_name}]]".lower() in raw.lower():
        return
    backup_file(plan_path, tag="planlink")
    atomic_write_text(plan_path, raw.rstrip() + f"\n\n📊 Анализ периода: [[{analysis_name}]]\n")


_ACTIVE_PROPER: set[str] | None = None


def _soft_lower_head(text: str) -> str:
    return enforce_lowercase_after_colon(lowercase_leading_word(text, _ACTIVE_PROPER), _ACTIVE_PROPER)


def _soft_lower_after_sphere_colon(text: str) -> str:
    return enforce_lowercase_after_colon(text, _ACTIVE_PROPER)


def _clean_step(raw: str, vindex: FullVaultIndex, linker=None) -> str:
    base = clean_typography(raw)
    linked = linker.link_text(base) if linker is not None else base
    s = auto_link_dates(vindex.reconcile_wikilinks(linked))
    s = re.sub(r"^(?:[-*]\s*)?\[[ xX-]\]\s*", "", s).lstrip("-•*– ").strip()
    return _soft_lower_head(s)


def _render_grouped_tasks(items: list[ReviewTask], vindex: FullVaultIndex, linker=None) -> str:
    """Группирует задачи по сферам: 1 шаг -> в одну строку, 2+ шага -> вложенные подзадачи с табуляцией."""
    grouped: dict[str, tuple[str, list[str]]] = {}
    order: list[str] = []
    for item in items:
        sp = vindex.reconcile_wikilinks(clean_typography(item.sphere)).strip().rstrip(":")
        sp_key = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), sp)) if sp else ""
        steps = [_clean_step(st, vindex, linker=linker) for st in item.steps if st and st.strip()]
        if not steps:
            continue
        if sp_key not in grouped:
            grouped[sp_key] = (sp, [])
            order.append(sp_key)
        seen = {norm_dedup_key(x) for x in grouped[sp_key][1]}
        for st in steps:
            dk = norm_dedup_key(st)
            if dk and dk not in seen:
                seen.add(dk)
                grouped[sp_key][1].append(st)

    lines: list[str] = []
    for key in order:
        sp, steps = grouped[key]
        if not steps:
            continue
        if not sp:
            for st in steps:
                lines.append(f"- [ ] {st}")
        elif len(steps) == 1:
            st = steps[0]
            head = norm_key(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), st[: len(sp) + 18]))
            lines.append(f"- [ ] {st}" if (key and head.startswith(key)) else f"- [ ] {sp}: {st}")
        else:
            lines.append(f"- [ ] {sp}:")
            for st in steps:
                lines.append(f"\t- [ ] {st}")
    return "\n".join(lines)


def _render_review(
    stats_line: str,
    cur_week_link: str | None,
    next_period_link: str,
    out: RichReviewOutput,
    vindex: FullVaultIndex,
    linker=None,
) -> str:
    def fix(s: str) -> str:
        base = clean_typography(s)
        linked = linker.link_text(base) if linker is not None else base
        res = auto_link_dates(vindex.reconcile_wikilinks(linked)).lstrip("-•*– ").strip()
        return _soft_lower_after_sphere_colon(res)

    goals_link = vindex.reconcile_wikilinks("[[цели|целям]]")
    focus_h = vindex.reconcile_wikilinks("[[Фокус внимания]]")
    parts = [stats_line, fix(out.executive_summary)]
    if out.goal_progress:
        parts.append(f"### Прогресс движения к {goals_link}\n" + "\n".join(f"- {fix(x)}" for x in out.goal_progress))
    if out.wins:
        parts.append("### Главные победы\n" + "\n".join(f"- {fix(x)}" for x in out.wins))
    if out.bottlenecks_and_distractions:
        parts.append("### Отвлечения и узкие места\n" + "\n".join(f"- {fix(x)}" for x in out.bottlenecks_and_distractions))
    if out.focus_items:
        parts.append(f"### {focus_h}:\n" + "\n".join(f"- {fix(x)}" for x in out.focus_items))
    if getattr(out, "kaizen_standards", None):
        parts.append("### ♻️ Кайдзен-стандарты и защита от потерь (SDCA / Пока-ёкэ)\n" + "\n".join(f"- {fix(x)}" for x in out.kaizen_standards))
    if cur_week_link and out.current_week_actions:
        cw_block = _render_grouped_tasks(out.current_week_actions, vindex, linker=linker)
        if cw_block:
            parts.append(f"### Корректировка плана на {cur_week_link}:\n{cw_block}")
    if out.next_period_actions:
        np_block = _render_grouped_tasks(out.next_period_actions, vindex, linker=linker)
        if np_block:
            parts.append(f"### Корректировка плана на {next_period_link}:\n{np_block}")
    return "\n\n".join(parts)



def _extract_plan_fact_block(plan_path: Path | None, period: str, ref_date: date, cfg: Config, vindex: FullVaultIndex) -> str:
    blocks: list[str] = []
    if plan_path and plan_path.exists():
        raw = plan_path.read_text(encoding="utf-8-sig", errors="ignore")
        done_items: list[str] = []
        open_items: list[str] = []
        in_f = False
        for ln in raw.splitlines():
            if ln.lstrip().startswith(FENCE):
                in_f = not in_f
                continue
            if in_f:
                continue
            tm = TASK_LINE_RE.match(ln)
            if not tm or not tm.group(2).strip():
                continue
            txt = auto_link_dates(vindex.reconcile_wikilinks(tm.group(2).strip()))
            if tm.group(1) in ("x", "X"):
                done_items.append(txt)
            elif tm.group(1) == " ":
                open_items.append(txt)
        if done_items or open_items:
            p_lines = [f"### 📋 Итог выполнения плана ([[{plan_path.stem}]])"]
            p_lines.append(f"– выполнено пунктов плана: {len(done_items)} | не выполнено: {len(open_items)}")
            if done_items:
                p_lines.append("– выполненные пункты плана:")
                for d_it in done_items[:25]:
                    p_lines.append(f"  – {d_it}")
            if open_items:
                p_lines.append("– невыполненные пункты плана (требуют решения или переноса):")
                for o_it in open_items[:25]:
                    p_lines.append(f"  – {o_it}")
            blocks.append("\n".join(p_lines))

    # Финансовый итог периода из finance_ledger.json (строго детерминированный расчет)
    try:
        import json
        from bricks.finance_engine import EXPENSE_CATEGORIES, FIN_LEDGER_PATH, _fmt_rub, _parse_user_registries, _resolve_finance_note_path, compute_finance_analytics
        if FIN_LEDGER_PATH.exists():
            data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            txs = list(data.get("transactions") or [])
            fin_p = _resolve_finance_note_path(cfg, vindex)
            _, uvals = _parse_user_registries(fin_p.read_text(encoding="utf-8-sig", errors="ignore") if fin_p.exists() else "")
            an = compute_finance_analytics(txs, uvals, ref_date=ref_date)
            f_lines = [f"### 💰 Финансовый итог периода ([[{fin_p.stem}]])" if fin_p.exists() else "### 💰 Финансовый итог периода"]
            if period == "week":
                f_lines.append(f"– доходы недели: {_fmt_rub(an['week_inc'])} | расходы недели: {_fmt_rub(an['week_exp_tot'])} | баланс: {_fmt_rub(an['week_inc'] - an['week_exp_tot'])}")
                for c, v in sorted(((k, val) for k, val in an["week_exp_by_cat"].items() if val > 0), key=lambda x: x[1], reverse=True):
                    f_lines.append(f"  – {c}: {_fmt_rub(v)}")
            elif period == "month":
                md = an["by_month"].get((ref_date.year, ref_date.month)) or {"income_active": 0.0, "income_passive": 0.0, "expenses_by_cat": {}}
                m_inc = md["income_active"] + md["income_passive"]
                m_exp = sum(md["expenses_by_cat"].values())
                f_lines.append(f"– доходы месяца: {_fmt_rub(m_inc)} (активный: {_fmt_rub(md['income_active'])}, пассивный: {_fmt_rub(md['income_passive'])})")
                f_lines.append(f"– расходы месяца: {_fmt_rub(m_exp)} | баланс месяца: {_fmt_rub(m_inc - m_exp)}")
                for c, v in sorted(((k, val) for k, val in md["expenses_by_cat"].items() if val > 0), key=lambda x: x[1], reverse=True):
                    f_lines.append(f"  – {c}: {_fmt_rub(v)}")
                f_lines.append(f"– правило 50/30/20 (год): база {an['pct_base']}% | гибкие {an['pct_wants']}% | накопления {an['pct_save']}%")
                f_lines.append(f"– целевая подушка (4 / 6 мес.): {_fmt_rub(an['cushion_4m'])} / {_fmt_rub(an['cushion_6m'])} (форс-мажор 1 мес.: {_fmt_rub(an['emergency_1m'])})")
            else:
                f_lines.append(f"– доходы года: {_fmt_rub(an['year_inc_tot'])} | расходы года: {_fmt_rub(an['year_exp_tot'])} | чистые сбережения: {_fmt_rub(an['year_net_savings'])}")
                for c, v in sorted(((k, val) for k, val in an["year_exp_by_cat"].items() if val > 0), key=lambda x: x[1], reverse=True):
                    f_lines.append(f"  – {c}: {_fmt_rub(v)}")
            blocks.append("\n".join(f_lines))
    except Exception as exc:
        log.warning("Не удалось добавить финансовый итог в обзор: %s", exc)
    return "\n\n".join(blocks)


def run_periodic_review(cfg: Config, vindex: FullVaultIndex, period: str, ref_date: date, prompts: PromptBundle | None = None) -> Path:
    # REVIEW_ZERO_GEMINI_FIN_FIRST_V13: финансовые итоги периода (0 запросов Gemini) закрываются ДО вызова LLM
    # V60_REVIEW_CASCADE_INTEGRATED: сквозная сверка каскада целей при периодическом обзоре
    try:
        from bricks.goal_cascade_engine import run_cross_level_goal_audit
        run_cross_level_goal_audit(cfg, vindex, ref_day=ref_date, write_notes=True)
    except Exception:
        pass
    try:
        from bricks.finance_periods_and_debts import close_financial_period_summaries
        close_financial_period_summaries(cfg, vindex, period, ref_date, dry_run=False)
    except Exception as _fps_exc:
        log.warning("[FIN_PERIOD_SUMMARY] Ошибка закрытия периода %s: %s", period, _fps_exc)
    global _ACTIVE_PROPER
    _ACTIVE_PROPER = prompts.proper_nouns if prompts else None
    cfg.goals_dir.mkdir(parents=True, exist_ok=True)
    goals_55 = _read_clean(vindex.find_note("Цели на 55 лет"), 2500)
    year_plan_name = f"План на {ref_date.year} год"
    year_body = _read_clean(vindex.find_note(year_plan_name), 2800)
    chunks: list[str] = []
    cur_week_link: str | None = None

    if period == "week":
        mon = ref_date - timedelta(days=ref_date.weekday())
        sun = mon + timedelta(days=6)
        next_mon = mon + timedelta(days=7)
        plan_name = f"неделя с {mon.strftime(cfg.date_format)} по {sun.strftime(cfg.date_format)}"
        analysis_name = f"Анализ {plan_name}"
        month_name = f"План на {MONTHS_RU[mon.month]} {mon.year}"
        next_period_link = f"[[неделя с {next_mon.strftime(cfg.date_format)} по {(next_mon + timedelta(days=6)).strftime(cfg.date_format)}]]"
        plan_path = vindex.find_note(plan_name)
        target_path = vindex.find_note(analysis_name) or (cfg.goals_dir / f"{analysis_name}.md")
        top_links = f"[[{plan_name}]]\n🧭 [[Цели на 55 лет]] -> [[{year_plan_name}]] -> [[{month_name}]]"

        dei_vals, done_t, open_t, days_found = [], 0, 0, 0
        for i in range(7):
            d = mon + timedelta(days=i)
            dei = calc_harada_dei(cfg, d)
            if dei:
                dei_vals.append(dei[2])
            p = vindex.dated_notes.get(d)
            if p and p.exists():
                days_found += 1
                body = _read_clean(p, 4500)
                dt_c, op_c = count_md_tasks(body)
                done_t += dt_c
                open_t += op_c
                chunks.append(f"#### День {d.strftime(cfg.date_format)}{f' | Харада DEI: {dei[2]}%' if dei else ''}\n{body}")

        avg_dei = f"{round(sum(dei_vals)/len(dei_vals))}%" if dei_vals else "нет данных"
        stats = f"**Метрики недели ([[{mon.strftime(cfg.date_format)}]] - [[{sun.strftime(cfg.date_format)}]]):** дней с записями: {days_found}/7 | средний DEI Харады: {avg_dei} | задачи в дневниках: закрыто {done_t}, открыто {open_t}"
        plan_ctx = _read_clean(vindex.find_note(month_name), 3000) + "\n\n" + _read_clean(plan_path, 3000)
        horizon_guide = f"Разбери неделю на основе всех дневников. Оставь current_week_actions пустым, а все корректировки на следующую неделю {next_period_link} положи в next_period_actions."

    elif period == "month":
        m_ru, m_gen = MONTHS_RU[ref_date.month], MONTHS_GEN_RU[ref_date.month]
        plan_name = f"План на {m_ru} {ref_date.year}"
        analysis_name = f"Анализ {m_gen} {ref_date.year} года"
        nm_y, nm_m = (ref_date.year + 1, 1) if ref_date.month == 12 else (ref_date.year, ref_date.month + 1)
        next_period_link = f"[[План на {MONTHS_RU[nm_m]} {nm_y}]]"
        plan_path = vindex.find_note(plan_name)
        target_path = vindex.find_note(analysis_name) or (cfg.goals_dir / f"{analysis_name}.md")
        top_links = f"[[{plan_name}]]\n🧭 [[Цели на 55 лет]] -> [[{year_plan_name}]]"

        last_dom = calendar.monthrange(ref_date.year, ref_date.month)[1]
        if ref_date.day < last_dom - 1:
            c_mon = ref_date - timedelta(days=ref_date.weekday())
            cur_week_link = f"[[неделя с {c_mon.strftime(cfg.date_format)} по {(c_mon + timedelta(days=6)).strftime(cfg.date_format)}]]"

        d_first, d_last = date(ref_date.year, ref_date.month, 1), date(ref_date.year, ref_date.month, last_dom)
        cur, weeks_found, weekly_analyses_found = d_first - timedelta(days=d_first.weekday()), 0, 0
        while cur <= d_last:
            wn = f"неделя с {cur.strftime(cfg.date_format)} по {(cur + timedelta(days=6)).strftime(cfg.date_format)}"
            an_p = vindex.find_note(f"Анализ {wn}")
            has_an = bool(an_p and an_p.exists())
            src_p = an_p if has_an else vindex.find_note(wn)
            wb = _read_clean(src_p, 5500)
            if wb:
                weeks_found += 1
                if has_an:
                    weekly_analyses_found += 1
                chunks.append(f"#### {src_p.stem}\n{wb}")
            cur += timedelta(days=7)

        dei_vals, daily_done, daily_open, days_logged = [], 0, 0, 0
        for i in range(last_dom):
            d = date(ref_date.year, ref_date.month, i + 1)
            if (x := calc_harada_dei(cfg, d)):
                dei_vals.append(x[2])
            dp = vindex.dated_notes.get(d)
            if dp and dp.exists():
                days_logged += 1
                db = _read_clean(dp, 1800)
                dt_c, op_c = count_md_tasks(db)
                daily_done += dt_c
                daily_open += op_c
                if weekly_analyses_found < 2 and db:
                    chunks.append(f"#### Дневник {d.strftime(cfg.date_format)}\n{db[:1200]}")

        avg_dei = f"{round(sum(dei_vals)/len(dei_vals))}%" if dei_vals else "нет данных"
        stats = f"**Метрики месяца ({m_ru} {ref_date.year}):** недельных анализов/планов: {weeks_found} | дневников: {days_logged}/{last_dom} | дней с Харадой: {len(dei_vals)} | средний DEI: {avg_dei} | задач закрыто {daily_done}, открыто {daily_open}"
        plan_ctx = _read_clean(plan_path, 4500)
        extra_cw = f"Тактические шаги до конца месяца для {cur_week_link} вынеси в current_week_actions, а шаги на {next_period_link} - в next_period_actions." if cur_week_link else f"Оставь current_week_actions пустым, шаги на {next_period_link} положи в next_period_actions."
        horizon_guide = f"Проведи глубокий синтез месяца на основе недельных анализов и дневников. {extra_cw}"

    elif period == "year":
        plan_name = year_plan_name
        analysis_name = f"Анализ {ref_date.year} года"
        next_period_link = f"[[План на {ref_date.year + 1} год]]"
        plan_path = vindex.find_note(plan_name)
        target_path = vindex.find_note(analysis_name) or (cfg.goals_dir / f"{analysis_name}.md")
        top_links = f"[[{plan_name}]]\n🧭 [[Цели на 55 лет]]"

        months_found, dei_vals = 0, []
        for m_num in range(1, 13):
            m_ru, m_gen = MONTHS_RU[m_num], MONTHS_GEN_RU[m_num]
            src_m = (
                vindex.find_note(f"Анализ {m_gen} {ref_date.year} года")
                or vindex.find_note(f"анализ месяца {m_ru} {ref_date.year}")
                or vindex.find_note(f"План на {m_ru} {ref_date.year}")
            )
            mb = _read_clean(src_m, 4500)
            if mb:
                months_found += 1
                chunks.append(f"#### {src_m.stem}\n{mb}")
            for d_num in range(1, calendar.monthrange(ref_date.year, m_num)[1] + 1):
                if (x := calc_harada_dei(cfg, date(ref_date.year, m_num, d_num))):
                    dei_vals.append(x[2])

        avg_dei = f"{round(sum(dei_vals)/len(dei_vals))}%" if dei_vals else "нет данных"
        stats = f"**Метрики года ({ref_date.year}):** месячных анализов/планов: {months_found}/12 | дней с Харадой: {len(dei_vals)} | средний DEI года: {avg_dei}"
        plan_ctx = year_body
        horizon_guide = f"Проведи стратегический аудит года относительно Целей на 55 лет и компании на $1 млрд. Оставь current_week_actions пустым, стратегические шаги на {next_period_link} положи в next_period_actions."
    else:
        raise ValueError(f"Неизвестный период: {period}")

    if not chunks:
        raise RuntimeError(f"Нет исходных заметок за период '{period}' ({plan_name}).")

    catalog = vindex.format_catalog_section(limit=4000)
    sys_prompt = f"""
{catalog}

{(prompts.global_system + chr(10)*2 + prompts.review_prompt).strip() if (prompts and (prompts.global_system or prompts.review_prompt)) else "Ты - личный стратегический аудитор основателя компании «Архитектор» (цель - компания на $1 млрд)."}
{horizon_guide}

### Цели на 55 лет:
{goals_55}

### План года:
{year_body}

### План анализируемого периода:
{plan_ctx}

Строгие правила заполнения JSON RichReviewOutput:
1. Пиши от первого лица (живой, честный стиль: "удалось", "подхожу к", "решил", "продолжаю", "не довел до конца"), без канцелярита, длинных тире и двойных двоеточий.
2. После двоеточия всегда пиши со строчной буквы (кроме имен собственных и аббревиатур).
3. МАКСИМАЛЬНО используй кликабельные вики-ссылки Obsidian из каталога выше по всему тексту: [[Точное имя]] или [[Точное имя|нужный падеж]] на сферы, правовые и судебные дела, финансы, проекты, людей, объекты и даты [[дд.мм.гггг]].
4. В goal_progress и focus_items каждый пункт начинай со сферы: "[[Сфера]]: текст со строчной буквы".
5. В current_week_actions и next_period_actions объединяй несколько шагов по одной сфере в один объект ReviewTask с массивом steps (чтобы они красиво отображались вложенными подзадачами).
6. ПРИЗМА КАЙДЗЕН: весь разбор строй строго по PDCA и устранению потерь 3M (Муда - пустые траты времени/денег/внимания, Мура - срывы ритма, Мури - перегрузка). В bottlenecks_and_distractions указывай корневую причину по «5 Почему», в kaizen_standards фиксируй новые рабочие стандарты (SDCA) и барьеры Пока-ёкэ, в next_period_actions ставь конкретные измеримые шаги.
""".strip()

    gemini = create_gemini_client(cfg)
    out = call_gemini_structured(
        gemini, cfg, sys_prompt,
        [f"Сформируй глубокий анализ периода '{period}' ({analysis_name}).\n{stats}\n\nМатериалы периода:\n" + ("\n\n".join(chunks))[:55000]],
        RichReviewOutput,
    )
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None
    rendered = _render_review(stats, cur_week_link, next_period_link, out, vindex, linker=linker)
    pf_block = _extract_plan_fact_block(plan_path, period, ref_date, cfg, vindex)
    full_rendered = (rendered.strip() + "\n\n" + pf_block.strip()) if pf_block else rendered.strip()
    if target_path.exists():
        backup_file(target_path, tag="analysis")
    atomic_write_text(target_path, f"{top_links.strip()}\n\n{full_rendered}\n")
    _ensure_backlink(plan_path, analysis_name)
    log.info("Анализ периода '%s' сохранен в: %s", period, target_path)
    # REVIEW_AUTO_CONTOUR_B_V41: автоматический пост-аудит анализа через кубик critical_auditor (если включен в LEGO)
    try:
        _bricks_cfg = getattr(cfg, "bricks", None) or getattr(cfg, "enabled_bricks", None) or {}
        if not isinstance(_bricks_cfg, dict) or _bricks_cfg.get("critical_auditor", True):
            from bricks.critical_auditor import append_audit_badge_to_review
            append_audit_badge_to_review(cfg, vindex, target_path)
    except Exception as _cab_exc:
        log.warning("[CRITICAL_AUDITOR] Пост-аудит анализа пропущен: %s", _cab_exc)
    return target_path

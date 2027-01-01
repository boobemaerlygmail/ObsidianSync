from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

from google.genai import types
from pydantic import BaseModel, Field

from bricks.audio_ai import call_gemini_structured, create_gemini_client
from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import PromptBundle
from bricks.vault_query import _search_candidate_notes
from bricks.local_db import log_audit, search_offline
from bricks.verifier_engine import CLASS_A_PATTERNS, privacy_class_a_scan


def _sanitize_class_a_text(text: str) -> tuple[str, list[str]]:
    if not text:
        return "", []
    res = privacy_class_a_scan(text)
    if not res["has_class_a"]:
        return text, []
    cleaned = text
    for rx in CLASS_A_PATTERNS.values():
        cleaned = rx.sub("bot***", cleaned)
    return cleaned, list(res["detected_types"])
from lego_core import (
    BASE_DIR,
    Config,
    FullVaultIndex,
    WIKILINK_RE,
    atomic_write_text,
    auto_link_dates,
    backup_file,
    clean_typography,
    enforce_lowercase_after_colon,
    log,
    lowercase_leading_word,
    redact_passwords_only,
    sanitize_secret,
    split_frontmatter,
)

HANDOFF_DIR = BASE_DIR / "handoff"
FIN_LEDGER_PATH = HANDOFF_DIR / "finance_ledger.json"
FSSP_LEDGER_PATH = HANDOFF_DIR / "fssp_ledger.json"
LAST_ANSWER_PATH = HANDOFF_DIR / "last_deep_answer.md"

FIN_TOPIC_RE = re.compile(r"финанс|бюджет|расход|доход|трат|подушк|зарплат|кредит|налог|статистик|рубл|сумм", flags=re.IGNORECASE)
FSSP_TOPIC_RE = re.compile(r"фссп|гуфссп|пристав|исполнительн|ип\b|арест|взыскан|прожиточн|ограничен|банк", flags=re.IGNORECASE)


class QuestionAnswerItem(BaseModel):
    question: str = Field(description="Чёткая формулировка выделенного вопроса (с фото, голоса, PDF или текста)")
    answer: str = Field(
        description="Исчерпывающий, предметный и структурированный ответ с сопоставлением входящих разъяснений, данных Obsidian и внешних источников; с цифрами, нормами и кликабельными [[ссылками]]"
    )
    confidence: str = Field(
        default="полный",
        description="Уровень полноты данных: 'полный', 'частичный' или 'требуются доп. данные'",
    )


class DeepAnswerOutput(BaseModel):
    topic_title: str = Field(description="Короткий точный заголовок темы разбора")
    executive_summary: str = Field(
        description="Краткое резюме и главный вывод (2-4 предложения) по итогам анализа всех источников"
    )
    qa_items: list[QuestionAnswerItem] = Field(
        default_factory=list,
        description="Развёрнутые исчерпывающие ответы по каждому выделенному вопросу",
    )
    cross_analysis_and_stats: list[str] = Field(
        default_factory=list,
        description="Сопоставление источников, расчётная статистика, выявленные совпадения и противоречия (Obsidian vs входящие материалы vs внешние данные)",
    )
    missing_info_gaps: list[str] = Field(
        default_factory=list,
        description="Что требуется установить дополнительно и чего не хватает в базе Obsidian для 100% закрытия вопроса (документы, даты, цифры, реквизиты)",
    )
    kaizen_next_steps: list[str] = Field(
        default_factory=list,
        description="Конкретные следующие шаги (Кайдзен / PDCA / защита от рисков Пока-ёкэ)",
    )
    used_vault_notes: list[str] = Field(
        default_factory=list,
        description="Точные имена заметок Obsidian, реально использованных при ответе",
    )


def _gather_structured_ledgers_context(query: str) -> str:
    blocks: list[str] = []
    if FIN_TOPIC_RE.search(query) and FIN_LEDGER_PATH.exists():
        try:
            d = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            txs = list(d.get("transactions") or [])
            if txs:
                recent = txs[:25]
                lines = [f"Финансовый реестр (всего операций: {len(txs)}, обновлено: {d.get('updated', '')}):"]
                for t in recent:
                    sgn = "+" if t.get("tx_type") != "expense" else "-"
                    lines.append(f"- {t.get('date_str')}: {sgn}{round(float(t.get('amount_rub') or 0))} руб. | {t.get('category')}: {t.get('description')}")
                blocks.append("\n".join(lines))
        except Exception:
            pass

    if FSSP_TOPIC_RE.search(query) and FSSP_LEDGER_PATH.exists():
        try:
            d = json.loads(FSSP_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases = list(d.get("cases") or [])
            if cases:
                lines = [f"Реестр ИП ФССП (всего дел: {len(cases)}, обновлено: {d.get('updated', '')}):"]
                for c in cases[:15]:
                    lines.append(
                        f"- {c.get('ip_number') or c.get('case_label')} | взыскатель: {c.get('creditor')} | "
                        f"сумма: {c.get('amount_rub')} | статус: {c.get('status')} | банки: {', '.join(c.get('banks') or [])}"
                    )
                blocks.append("\n".join(lines))
        except Exception:
            pass

    return "\n\n".join(blocks)


def collect_obsidian_evidence(
    cfg: Config,
    vindex: FullVaultIndex,
    query: str,
    max_notes: int = 12,
    max_chars: int = 28000,
) -> tuple[str, list[str]]:
    candidates = _search_candidate_notes(cfg, vindex, query, limit=max_notes)
    blocks: list[str] = []
    used_stems: list[str] = []
    total_len = 0

    for sc, path, snippet in candidates:
        rel = str(path.relative_to(cfg.vault_root)).replace("\\", "/")
        blk = f"=== Заметка Obsidian: [[{path.stem}]] ({rel}, score={sc:.1f}) ===\n{snippet}"
        if total_len + len(blk) > max_chars and blocks:
            break
        blocks.append(blk)
        used_stems.append(path.stem)
        total_len += len(blk)

    try:
        fts_hits = search_offline(query, limit=6)
        seen_lower = {s.lower() for s in used_stems}
        for hit in fts_hits:
            st = str(hit.get("stem") or "").strip()
            if not st or st.lower() in seen_lower:
                continue
            rel = str(hit.get("rel_path") or st)
            snip = str(hit.get("snip") or "").strip()
            if not snip:
                continue
            blk = f"=== Локальный индекс FTS5: [[{st}]] ({rel}) ===\n{snip}"
            if total_len + len(blk) > max_chars + 4000 and blocks:
                break
            blocks.append(blk)
            used_stems.append(st)
            seen_lower.add(st.lower())
            total_len += len(blk)
    except Exception as exc:
        log.warning("[DEEP_ANSWER] FTS5 поиск пропущен: %s", sanitize_secret(str(exc)))

    ledgers = _gather_structured_ledgers_context(query)
    if ledgers:
        blocks.append("=== Структурированные реестры ObsidianSync ===\n" + ledgers)

    try:
        from bricks.memory_bridge import get_dual_memory_context
        dual_mem = get_dual_memory_context(query, max_facts=6)
        mem_parts: list[str] = []
        hs_txt = (dual_mem.get("hindsight") or "").strip()
        ho_txt = (dual_mem.get("honcho") or "").strip()
        if hs_txt and not hs_txt.startswith("[Hindsight недоступен"):
            mem_parts.append("Факты Hindsight:\n" + hs_txt[:2200])
        if ho_txt and "[Honcho недоступен" not in ho_txt:
            mem_parts.append("Контекст и профиль Honcho:\n" + ho_txt[:1600])
        if mem_parts:
            blocks.append("=== Долговременная память (Hindsight + Honcho) ===\n" + "\n\n".join(mem_parts))
    except Exception as exc:
        log.warning("[DEEP_ANSWER] Слой памяти Hindsight/Honcho пропущен: %s", sanitize_secret(str(exc)))

    return ("\n\n".join(blocks) if blocks else "(Релевантных заметок в Obsidian по данному запросу не найдено.)"), used_stems


def fetch_external_web_research(
    gemini,
    cfg: Config,
    query: str,
    context_hint: str = "",
) -> tuple[str, list[tuple[str, str]]]:
    """Фаза 1: внешний поиск через Google Search Grounding (возвращает текст справки и реальные URL)."""
    if not query.strip():
        return "", []
    prompt = (
        "Проведи точный актуальный внешний поиск и аналитику по запросу пользователя (РФ, актуальные нормы, практика, факты, статистика). "
        "Дай структурированную проверяемую справку без воды и выдумывания.\n\n"
        f"Запрос: {query.strip()}\n"
        + (f"Контекст задачи: {context_hint[:1500]}" if context_hint.strip() else "")
    )
    # DEEP_ANSWER_SEARCH_VERIFIED_V3: flash-first + Circuit Breaker (read/write) + точный HTTP-код + VPN-400 ретрай + телеметрия
    models = []
    for _cand_m in (cfg.gemini_fallback_model, cfg.gemini_model):
        if _cand_m and _cand_m not in models:
            models.append(_cand_m)

    for m_name in models:
        try:
            from bricks.audio_ai import get_model_pause_info
            if get_model_pause_info(m_name):
                log.warning('[DEEP_ANSWER] Пропуск %s (активна пауза квоты Circuit Breaker).', m_name)
                continue
        except Exception:
            pass
        for _attempt in (1, 2):
            try:
                resp = gemini.models.generate_content(
                    model=m_name,
                    contents=[prompt],
                    config=types.GenerateContentConfig(
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                        temperature=0.2,
                    ),
                )
                try:
                    from bricks.token_optimizer import log_gemini_usage
                    log_gemini_usage(m_name, 'DeepAnswerSearch', resp, 'routine')
                except Exception:
                    pass
                txt = (getattr(resp, 'text', None) or '').strip()
                urls: list[tuple[str, str]] = []
                seen_u: set[str] = set()
                cands = getattr(resp, 'candidates', None) or []
                if cands:
                    gm = getattr(cands[0], 'grounding_metadata', None)
                    chunks = getattr(gm, 'grounding_chunks', None) or []
                    for ch in chunks:
                        web = getattr(ch, 'web', None)
                        uri = (getattr(web, 'uri', None) or '').strip() if web else ''
                        title = (getattr(web, 'title', None) or uri).strip() if web else ''
                        if uri and uri not in seen_u:
                            seen_u.add(uri)
                            urls.append((title[:90], uri))
                if txt:
                    log.info('[DEEP_ANSWER] Внешний поиск (%s) выполнен: %d симв., источников: %d', m_name, len(txt), len(urls))
                    return txt[:12000], urls[:10]
                break
            except Exception as exc:
                err_s = sanitize_secret(str(exc))
                code = getattr(exc, 'code', None)
                if not isinstance(code, int):
                    _mc = re.search(r'(?:HTTP(?:/1\.[01])?\s+|\bcode\D{0,4})(\d{3})\b', err_s, re.I)
                    code = int(_mc.group(1)) if _mc else None
                if code in (401, 403):
                    raise
                if code == 400 and 'location is not supported' in err_s.lower() and _attempt == 1:
                    import time as _t_da
                    log.warning('[DEEP_ANSWER] Временный сбой VPN (400 location) на %s - повтор через 3 с...', m_name)
                    _t_da.sleep(3)
                    continue
                try:
                    from bricks.audio_ai import DEFAULT_402_PAUSE_SEC, DEFAULT_DAILY_PAUSE_SEC, is_daily_or_billing_quota, parse_retry_delay_sec, set_model_pause
                    if code == 402:
                        set_model_pause(m_name, DEFAULT_402_PAUSE_SEC, 'HTTP 402 (исчерпаны кредиты)', code=402)
                    elif code == 429 or 'resource_exhausted' in err_s.lower():
                        r_sec = parse_retry_delay_sec(err_s)
                        if is_daily_or_billing_quota(err_s, r_sec):
                            set_model_pause(m_name, (r_sec + 60) if r_sec else DEFAULT_DAILY_PAUSE_SEC, 'HTTP 429 (суточная квота Free Tier)', code=429)
                except Exception:
                    pass
                log.warning('[DEEP_ANSWER] Внешний поиск (%s) недоступен: %s', m_name, err_s[:180])
                break
    return "", []


def render_deep_answer_markdown(
    out: DeepAnswerOutput,
    vindex: FullVaultIndex,
    linker: EntityLinker | None,
    proper_nouns: set[str] | None,
    web_sources: list[tuple[str, str]] | None = None,
    fallback_vault_stems: list[str] | None = None,
) -> tuple[str, str]:
    def pol(s: str) -> str:
        c = clean_typography(s).strip()
        linked = linker.link_text(c) if linker is not None else c
        return enforce_lowercase_after_colon(auto_link_dates(vindex.reconcile_wikilinks(linked)), extra_proper=proper_nouns)

    now_hm = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M")
    title = pol(out.topic_title or "Аналитический разбор запроса")
    lines: list[str] = [
        f"### 📌 {title} ({now_hm})",
        pol(out.executive_summary),
    ]

    if out.qa_items:
        lines.extend(["", "#### Выделенные вопросы и исчерпывающие ответы"])
        for idx, qa in enumerate(out.qa_items, start=1):
            q_txt = pol(qa.question)
            a_txt = pol(qa.answer)
            conf = f" *[{qa.confidence}]*" if qa.confidence else ""
            lines.append(f"{idx}. **{q_txt}**{conf}")
            lines.append(f"   – {lowercase_leading_word(a_txt, proper_nouns)}")

    if out.cross_analysis_and_stats:
        lines.extend(["", "#### Сопоставление источников и статистика"])
        for item in out.cross_analysis_and_stats:
            lines.append(f"– {lowercase_leading_word(pol(item), proper_nouns)}")

    if out.missing_info_gaps:
        lines.extend(["", "#### Что требуется установить дополнительно (пробелы в базе)"])
        for gap in out.missing_info_gaps:
            lines.append(f"– {lowercase_leading_word(pol(gap), proper_nouns)}")
    else:
        lines.extend(["", "#### Что требуется установить дополнительно (пробелы в базе)", "– критических пробелов по текущему запросу не выявлено"])

    if out.kaizen_next_steps:
        lines.extend(["", "#### Рекомендуемые шаги (Кайдзен / PDCA)"])
        for stp in out.kaizen_next_steps:
            lines.append(f"– {lowercase_leading_word(pol(stp), proper_nouns)}")

    # Источники Obsidian (только реально существующие заметки) + внешние URL
    src_stems: list[str] = []
    seen_s: set[str] = set()
    for st in list(out.used_vault_notes or []) + list(fallback_vault_stems or []):
        clean_st = st.strip().strip("[]").split("|")[0].split("/")[-1].strip()
        if clean_st and clean_st.lower() not in seen_s and vindex.find_note(clean_st):
            seen_s.add(clean_st.lower())
            src_stems.append(f"[[{clean_st}]]")

    if src_stems or web_sources:
        lines.extend(["", "#### Использованные источники"])
        if src_stems:
            lines.append("– база Obsidian: " + ", ".join(src_stems[:15]))
        if web_sources:
            lines.append("– внешние источники (поиск):")
            for w_title, w_url in web_sources[:8]:
                lines.append(f"  – [{clean_typography(w_title)}]({w_url})")

    obs_md = "\n".join(lines).strip()

    # Компактная версия для Telegram
    tg_lines = [f"🧠 {WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), title)}", ""]
    tg_lines.append(WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), pol(out.executive_summary)))
    if out.qa_items:
        tg_lines.append("")
        for idx, qa in enumerate(out.qa_items[:8], start=1):
            q_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), pol(qa.question))
            a_plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), pol(qa.answer))
            tg_lines.append(f"{idx}. {q_plain}\n– {a_plain[:420]}")
    if out.missing_info_gaps:
        tg_lines.append("\n⚠️ Не хватает в базе / нужно установить:")
        for g in out.missing_info_gaps[:6]:
            tg_lines.append(f"– {WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), pol(g))}")
    tg_md = "\n".join(tg_lines).strip()
    if len(tg_md) > 3900:
        tg_md = tg_md[:3860].rsplit("\n", 1)[0] + "\n… (полный разбор сохранён в Obsidian)"
    return obs_md, tg_md


def run_deep_answer(
    cfg: Config,
    vindex: FullVaultIndex,
    prompts: PromptBundle | None = None,
    query: str = "",
    media_contents: list | None = None,
    extra_text_context: str = "",
    enable_web: bool = True,
    ref_day: date | None = None,
) -> dict:
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    today = ref_day if ref_day is not None else date.today()
    today_str = today.strftime(cfg.date_format)
    proper_nouns = prompts.proper_nouns if prompts else None
    linker = EntityLinker(vindex, prompts) if cfg.enable_auto_entity_links else None

    search_seed = (query + "\n" + extra_text_context[:1500]).strip()
    vault_evidence, matched_stems = collect_obsidian_evidence(cfg, vindex, search_seed)

    safe_query, hits_q = _sanitize_class_a_text(query)
    safe_extra, hits_e = _sanitize_class_a_text(extra_text_context)
    safe_vault, hits_v = _sanitize_class_a_text(vault_evidence)
    class_a_hits = sorted(set(hits_q + hits_e + hits_v))
    if class_a_hits:
        query = safe_query
        extra_text_context = safe_extra
        vault_evidence = safe_vault
        if enable_web:
            enable_web = False
            log.warning("[DEEP_ANSWER] Обнаружены данные класса A (%s) - внешний веб-поиск отключен, секреты замаскированы.", ", ".join(class_a_hits))
        try:
            log_audit("deep_answer_privacy_redacted", {"detected_types": class_a_hits, "web_disabled": True})
        except Exception:
            pass

    gemini = create_gemini_client(cfg)
    web_text, web_sources = ("", [])
    if enable_web and search_seed:
        web_text, web_sources = fetch_external_web_research(gemini, cfg, query or extra_text_context[:400], extra_text_context)

    catalog = vindex.format_catalog_section(limit=1500)
    sys_prompt = f"""
Ты - ведущий системный аналитик, юрист-стратег и Кайдзен-архитектор личной базы знаний Obsidian (дата: {today_str}).
Твоя задача - выдать ИСЧЕРПЫВАЮЩИЙ, структурированный, доказательный ответ (уровня глубокого аналитического поиска), сопоставив 3 источника:
1) Входящие материалы (фото вопросов, голосовые разъяснения, PDF, текст).
2) Массив базы знаний Obsidian (заметки, дневники, реестры финансов и ФССП).
3) Внешние актуальные данные из поиска (если переданы).

{catalog}

Строгие правила JSON DeepAnswerOutput:
1. Выдели КАЖДЫЙ отдельный вопрос из фото, голоса, PDF или текста в массив qa_items и дай на каждый развёрнутый, конкретный, исчерпывающий ответ с цифрами, датами, нормами и ссылками на существующие заметки [[Имя]].
2. В cross_analysis_and_stats приведи сводную статистику, сопоставление фактов и выявленные противоречия между входящими разъяснениями, базой Obsidian и внешними источниками.
3. В missing_info_gaps ОБЯЗАТЕЛЬНО чётко перечисли, чего не хватает в базе Obsidian и какие факты/документы/реквизиты требуется установить дополнительно.
4. В kaizen_next_steps предложи практические шаги по Кайдзен (PDCA / Пока-ёкэ).
5. НИКОГДА не выдумывай факты и не создавай ссылки на несуществующие заметки (кроме дат [[дд.мм.гггг]]). Без длинных тире (только " - ") и без двойных двоеточий.
""".strip()

    contents: list = [f"Дата анализа: {today_str}."]
    if query.strip():
        contents.append(f"Основной запрос / тема:\n{redact_passwords_only(query.strip())}")
    if extra_text_context.strip():
        contents.append(f"Дополнительный входящий контекст / разъяснения:\n{redact_passwords_only(extra_text_context.strip()[:16000])}")
    if media_contents:
        contents.append("Входящие мультимодальные материалы (фото вопросов, голосовые разъяснения, PDF):")
        contents.extend(media_contents)
    contents.append(f"Данные из массива Obsidian Vault:\n{vault_evidence}")
    if web_text:
        contents.append(f"Данные из внешнего веб-поиска (Google Search):\n{web_text}")

    out = call_gemini_structured(gemini, cfg, sys_prompt, contents, DeepAnswerOutput)
    obs_md, tg_md = render_deep_answer_markdown(
        out,
        vindex=vindex,
        linker=linker,
        proper_nouns=proper_nouns,
        web_sources=web_sources,
        fallback_vault_stems=matched_stems,
    )
    atomic_write_text(LAST_ANSWER_PATH, obs_md + "\n")
    try:
        log_audit(
            "deep_answer_completed",
            {
                "topic": out.topic_title,
                "questions_count": len(out.qa_items),
                "gaps_count": len(out.missing_info_gaps),
                "web_sources_count": len(web_sources),
                "class_a_redacted": class_a_hits,
            },
        )
    except Exception:
        pass
    try:
        from bricks.memory_bridge import log_turn_to_honcho
        u_msg = (query or "").strip() or (extra_text_context or "").strip()[:500]
        a_msg = (tg_md or obs_md or "").strip()[:1500]
        if u_msg and a_msg:
            log_turn_to_honcho(u_msg, a_msg)
    except Exception as exc:
        log.warning("[DEEP_ANSWER] Запись диалога в Honcho пропущена: %s", sanitize_secret(str(exc)))
    log.info(
        "[DEEP_ANSWER] Подготовлен ответ '%s' (вопросов: %d, пробелов: %d, веб-источников: %d)",
        out.topic_title, len(out.qa_items), len(out.missing_info_gaps), len(web_sources),
    )
    return {
        "topic": out.topic_title,
        "questions_count": len(out.qa_items),
        "gaps_count": len(out.missing_info_gaps),
        "web_sources_count": len(web_sources),
        "obsidian_markdown": obs_md,
        "telegram_markdown": tg_md,
        "last_answer_path": str(LAST_ANSWER_PATH),
    }
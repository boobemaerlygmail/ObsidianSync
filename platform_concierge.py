import hashlib
import os
import re
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from google.genai import types

from bricks.audio_ai import (
    INLINE_PAYLOAD_LIMIT_BYTES,
    FatalGeminiError,
    call_gemini_structured,
    create_gemini_client,
    optional_stt_prepass,
    preprocess_audio,
    wait_for_file_active,
)
from bricks.completion_sync import apply_completions, collect_open_candidates, format_open_candidates_for_prompt
from bricks.daily_writer import (
    CHECKBOX_PREFIX_RE,
    build_daily_prompt,
    build_evening_journal_prompt,
    normalize_reflection_output,
    render_daily_template,
    render_evening_journal_markdown,
    render_reflection_blocks,
    write_daily_reflection,
    append_obsidian_notification,
    close_previous_day_uncompleted,
    write_deep_answer_section,
    write_evening_journal,
)
from bricks.domain_router import apply_domain_entries, format_domain_routes_for_prompt, parse_domain_routes, select_routes_for_context
from bricks.entity_linker import EntityLinker
from bricks.harada_sync import calc_harada_dei
from bricks.plan_router import route_tasks_to_plans
from bricks.prompt_loader import PromptBundle, load_prompt_bundle
from bricks.reminder_engine import (
    export_and_sync_schedule,
    format_daily_telegram_digest,
    format_upcoming_reminders_text,
    is_quiet_hours,
    run_reminders_tick,
)
from bricks.review_engine import run_periodic_review
from bricks.task_lifecycle import (
    apply_lifecycle_updates,
    ensure_control_registry,
    format_control_and_paused_for_day,
    format_lifecycle_for_prompt,
    ingest_manual_day_control_paused,
    load_control_and_paused,
)
from bricks.tg_ingest import (
    TelegramBotClient,
    parse_telegram_message,
    peek_waiting_count,
    pull_to_spool,
    resolve_pending_media_path,
)
from bricks.car_audit import run_car_audit as exec_car_audit
from bricks.people_audit import run_people_audit as exec_people_audit
from bricks.vault_hygiene import run_vault_hygiene
from bricks.daily_changes import CHANGES_HEADING_RE, sync_daily_changes as exec_daily_changes
from bricks.deep_answer import run_deep_answer as exec_deep_answer
from bricks.fssp_audit import run_fssp_audit as exec_fssp_audit
from bricks.finance_engine import run_finance_audit as exec_finance_audit
from bricks.vault_query import answer_vault_query, extract_photo_capture_dt, is_text_lookup_query
from lego_core import (
    LOCK_FILE,
    SKIP_DIR_NAMES,
    WIKILINK_RE,
    Config,
    EveningJournalOutput,
    FullVaultIndex,
    ReflectionOutput,
    SingleInstanceLock,
    clean_typography,
    collect_second_brain_context,
    enforce_lowercase_after_colon,
    find_tool,
    load_state,
    log,
    redact_passwords_only,
    sanitize_secret,
    save_chat_id_to_env,
    save_state,
    split_frontmatter,
    strip_code_blocks,
)


def _strip_links_for_tg(text: str) -> str:
    cleaned = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text).replace("**", "")
    cleaned = re.sub(r"\s*\*\(из\s+[^)]+\)\*", "", cleaned, flags=re.IGNORECASE).strip()
    return re.sub(r"(^|[\s–\-•])машин(?=:)", r"\1Машина", cleaned, flags=re.IGNORECASE)


def format_sync_telegram_report(
    day_name: str,
    msg_count: int,
    norm_data: dict,
    comp_res: dict[str, list[str]],
    domain_updates: list[str],
    routed_cnt: int,
    uncompleted_cnt: int,
    dei: tuple[int, int, int] | None,
    lifecycle_updates: list[str] | None = None,
) -> str:
    blocks: list[str] = []

    task_groups = norm_data.get("task_groups") or []
    plan_lines: list[str] = []
    for gkind, title, t_date, ts in task_groups:
        term = t_date if (gkind == "specific_date" and t_date) else _strip_links_for_tg(title).removeprefix("На ").strip()
        for t in ts:
            plain_t = _strip_links_for_tg(CHECKBOX_PREFIX_RE.sub("", t))
            if plain_t:
                plan_lines.append(f"– {plain_t} (внесено в план: {term})")
    if plan_lines:
        blocks.append("🔔 Запланировано:\n" + "\n".join(plan_lines))

    done_tasks = comp_res.get("done_tasks") or []
    done_harada = comp_res.get("done_harada") or []
    if done_tasks or done_harada:
        d_lines = ["☑️ Отмечено выполненным:"]
        for dt in done_tasks[:8]:
            d_lines.append(f"– {_strip_links_for_tg(dt)}")
        for dh in done_harada[:8]:
            d_lines.append(f"– Харада: {_strip_links_for_tg(dh)}")
        if dei:
            d_lines.append(f"– DEI Харады: {dei[2]}% ({dei[0]}/{dei[1]})")
        blocks.append("\n".join(d_lines))

    needs_confirm = comp_res.get("needs_confirm") or []
    if needs_confirm:
        blocks.append("⚠️ Требует подтверждения:\n" + "\n".join(f"– {_strip_links_for_tg(nc)}" for nc in needs_confirm[:5]))

    if lifecycle_updates:
        blocks.append("🟥 Контроль, пауза и ход выполнения:\n" + "\n".join(f"– {_strip_links_for_tg(lu)}" for lu in lifecycle_updates[:10]))
    if domain_updates:
        blocks.append("📝 Внесено в профильные заметки:\n" + "\n".join(f"– {_strip_links_for_tg(du)}" for du in domain_updates[:8]))

    if not blocks:
        return ""

    full = "\n\n".join(blocks)
    if len(full) > 3850:
        full = full[:3820].rsplit("\n", 1)[0] + "\n… (подробности в Obsidian)"
    return full

def _is_evening_finalize_window(now: datetime, evening_hour: int, cutoff_hour: int) -> bool:
    return (
        now.hour > evening_hour
        or (now.hour == evening_hour and now.minute >= 30)
        or now.hour < cutoff_hour
    )


def _day_content_digest(raw_text: str) -> str:
    from bricks.daily_writer import JOURNAL_HEADING_RE, NOTIFY_HEADING_RE, _strip_tomorrow_footer
    from lego_core import find_outside_fences, find_section_end

    _, body = split_frontmatter(raw_text)
    clean = _strip_tomorrow_footer(body)
    for rx in (JOURNAL_HEADING_RE, NOTIFY_HEADING_RE, CHANGES_HEADING_RE):
        sec = find_outside_fences(clean, rx)
        if sec:
            h_start, h_end, m = sec
            s_end = find_section_end(clean, h_end, len(m.group("hashes")))
            clean = clean[:h_start] + clean[s_end:]
    norm = re.sub(r"\s+", " ", clean).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class BrickSpec:
    name: str
    title: str
    critical: bool
    enabled: bool


class ConciergePlatform:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.registry: dict[str, BrickSpec] = {
            "prompt_loader": BrickSpec("prompt_loader", "Системные инструкции из Obsidian", False, True),
            "entity_linker": BrickSpec("entity_linker", "Автолинковка сущностей и тезок", False, cfg.enable_auto_entity_links),
            "tg_ingest": BrickSpec("tg_ingest", f"Прием ({cfg.ingest_mode})", True, True),
            "audio_ai": BrickSpec("audio_ai", f"Аудио + ИИ ({cfg.gemini_model})", True, True),
            "harada_sync": BrickSpec("harada_sync", "Квадрат Харады (SSOT)", False, cfg.enable_auto_complete),
            "completion_sync": BrickSpec("completion_sync", "Автоотметка [x] задач и Харады", False, cfg.enable_auto_complete),
            "task_lifecycle": BrickSpec("task_lifecycle", "Контроль (06:00), отложенные (06:05) и ход выполнения [/]", False, True),
            "domain_router": BrickSpec("domain_router", "Запись фактов в профильные заметки", False, cfg.enable_domain_router),
            "daily_writer": BrickSpec("daily_writer", "Дневник, вечерний журнал и остаток дня", True, True),
            "plan_router": BrickSpec("plan_router", "Сквозное планирование (день/неделя/месяц/год)", False, cfg.enable_plan_router),
            "reminder_engine": BrickSpec("reminder_engine", "Напоминания (05:50, -3ч/-1ч/-10м, вс 21:00)", False, cfg.enable_reminders),
            "review_engine": BrickSpec("review_engine", "Каскадные анализы (неделя/месяц/год)", False, True),
            "vault_hygiene": BrickSpec("vault_hygiene", "Гигиена и аудит Vault", False, True),
            "people_audit": BrickSpec("people_audit", "Досье и дерево истории по персонажам", False, True),
            "vault_query": BrickSpec("vault_query", "Справочный поиск адресов, телефонов и досье", False, True),
            "finance_engine": BrickSpec("finance_engine", "Финансовый учет, 13 категорий, подушка и SMART-цели", False, True),
            "daily_changes": BrickSpec("daily_changes", "Ежедневная сводка всех изменений дня и ручных правок", False, True),
            "fssp_audit": BrickSpec("fssp_audit", "Реестр и хронология исполнительных производств (ФССП)", False, True),
            "deep_answer": BrickSpec("deep_answer", "Исчерпывающие ответы, аналитика и статистика (Obsidian + Web)", False, True),
            "car_audit": BrickSpec("car_audit", "Аудит и дерево истории/таблиц машины", False, True),
            "unified_storage": BrickSpec("unified_storage", "Единый стандарт хранения и кликабельности дат", False, True),
            "finance_periods_and_debts": BrickSpec("finance_periods_and_debts", "Обязательства (долг и ФССП), /debt и итоги периодов", False, True),
            "active_director_v4": BrickSpec("active_director_v4", "Активный штаб, диалог /reply, дорожные совещания, Гант Дома", False, True),
            "critical_auditor": BrickSpec("critical_auditor", "Изолированный аудит Контура Б (Gemini и PAL v4.0)", True, True),
            "business_architect": BrickSpec("business_architect", "Бизнес-архитектор v4.2 (/biz: 12 модулей, строгий PAL, RFC 6902, Контур Б)", True, True),
            "tg_nav_menu": BrickSpec("tg_nav_menu", "Категоризированное кнопочное меню Telegram (6 папок + голосовой режим)", False, True),
            "task_ssot_sync": BrickSpec("task_ssot_sync", "Двусторонняя синхронизация задач SQLite SSOT (^tNNN + Кайдзен)", False, True),
            "ai_gateway": BrickSpec("ai_gateway", "Универсальный шлюз провайдеров ИИ (Gemini / OpenAI-API / Privacy Gate)", False, True),
        }

    def list_bricks(self) -> list[str]:
        return [f"{b.name}({'ON' if b.enabled else 'OFF'})" for b in self.registry.values()]

    def dispatch(self, brick_name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        spec = self.registry.get(brick_name)
        if spec and not spec.enabled:
            log.info("[PLATFORM] Кубик '%s' отключен в .env - пропуск.", brick_name)
            return None
        t0 = time.monotonic()
        try:
            result = fn(*args, **kwargs)
            log.info("[PLATFORM] Кубик '%s' выполнен за %d мс.", brick_name, int((time.monotonic() - t0) * 1000))
            return result
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            clean_err = sanitize_secret(str(exc), self.cfg.bot_token)
            if spec and not spec.critical:
                log.error("[PLATFORM] Некритичный кубик '%s' дал сбой за %d мс: %s", brick_name, ms, clean_err)
                return None
            log.error("[PLATFORM] Критичный кубик '%s' остановлен за %d мс: %s", brick_name, ms, clean_err)
            raise

    def _make_linker(self, vindex: FullVaultIndex, prompts: PromptBundle) -> EntityLinker | None:
        return EntityLinker(vindex, prompts) if self.cfg.enable_auto_entity_links else None

    def _find_referenced_pdfs(self, text: str, exclude_names: set[str] | None = None) -> list[Path]:
        names = {m.lower() for m in re.findall(r"[\w.-]+\.pdf\b", text or "", flags=re.IGNORECASE)}
        if exclude_names:
            names -= {n.lower() for n in exclude_names}
        if not names:
            return []
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(self.cfg.vault_root):
            dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIR_NAMES and not d.startswith(".")]
            cur = Path(dirpath)
            for fn in filenames:
                if fn.lower() in names:
                    p = cur / fn
                    if p.exists() and 0 < p.stat().st_size <= INLINE_PAYLOAD_LIMIT_BYTES:
                        found.append(p)
                        names.discard(fn.lower())
                        if len(found) >= 3 or not names:
                            return found
        return found

    def _build_index_and_prompts(self) -> tuple[FullVaultIndex, PromptBundle]:
        vindex = FullVaultIndex.build(self.cfg)
        prompts = self.dispatch("prompt_loader", load_prompt_bundle, self.cfg, vindex) or PromptBundle()
        if prompts.link_blacklist:
            vindex.apply_blacklist(prompts.link_blacklist)
        return vindex, prompts

    def _parse_cmd_date(self, period: str, raw_arg: str) -> date:
        arg = raw_arg.strip()
        if not arg:
            return date.today()
        if period == "year" and arg.isdigit() and len(arg) == 4:
            return date(int(arg), 12, 31)
        return datetime.strptime(arg, self.cfg.date_format).date()

    def run_reminders_preview(self) -> str:
        vindex, _ = self._build_index_and_prompts()
        events = self.dispatch('reminder_engine', export_and_sync_schedule, self.cfg, vindex) or []
        cloud_on = bool(self.cfg.cf_reminder_url and self.cfg.cf_reminder_key)
        return format_upcoming_reminders_text(events, cloud_enabled=cloud_on)

    def _enqueue_deferred_tg(self, state: dict, text: str) -> None:
        if not text or not text.strip():
            return
        q = list(state.get("deferred_tg_notifications") or [])
        q.append({"ts": datetime.now().astimezone().strftime("%d.%m.%Y %H:%M"), "text": text.strip()[:1200]})
        state["deferred_tg_notifications"] = q[-30:]
        save_state(state)

    def flush_deferred_tg_notifications(self, bot: TelegramBotClient) -> int:
        if self.cfg.allowed_chat_id is None or is_quiet_hours():
            return 0
        st = load_state()
        items = list(st.get("deferred_tg_notifications") or [])
        if not items:
            return 0
        chunks = [f"[{it.get('ts', '')}]\n{it.get('text', '')}" for it in items if it.get("text")]
        st["deferred_tg_notifications"] = []
        save_state(st)
        if not chunks:
            return 0
        header = "🌙 Сводка ночной обработки (все сохранено в Obsidian):\n\n"
        body = "\n\n---\n\n".join(chunks)
        msg = header + body
        if len(msg) > 3900:
            msg = msg[:3870].rsplit("\n", 1)[0] + "\n… (подробности в Obsidian)"
        bot.send_message(self.cfg.allowed_chat_id, msg)
        log.info("Отправлена утренняя сводка ночных уведомлений (%d шт.).", len(chunks))
        return len(chunks)

    def run_reminders_tick(self, bot: TelegramBotClient) -> int:
        # FAST_TICK_5MIN_ENABLED: напоминания каждую минуту, быстрые команды Telegram раз в 5 минут
        vindex, _ = self._build_index_and_prompts()
        sent = self.dispatch('reminder_engine', run_reminders_tick, self.cfg, vindex, bot) or 0
        sent += self.flush_deferred_tg_notifications(bot)
        import time as _t
        slow_cmds = {'/car_audit', '/audit_b', '/biz', '/бизнес', '/people_audit', '/finance', '/fssp_audit', '/week', '/month', '/year', '/close_day'}
        try:
            st_chk = load_state()
            last_ts = float(st_chk.get('last_fast_tg_poll_ts') or 0)
            if (_t.time() - last_ts) < 290:
                return sent
            with SingleInstanceLock(LOCK_FILE):
                st = load_state()
                st['last_fast_tg_poll_ts'] = _t.time()
                self.dispatch('tg_ingest', pull_to_spool, bot, self.cfg, st)
                cmds = list(st.get('commands') or [])
                fast_q, keep_q = [], []
                for c_txt in cmds:
                    head = c_txt.strip().split(maxsplit=1)[0].split('@')[0].lower() if c_txt.strip() else ''
                    if head in slow_cmds:
                        keep_q.append(c_txt)
                    elif head:
                        fast_q.append(c_txt)
                if fast_q:
                    st['commands'] = keep_q
                    save_state(st)
                    for c_txt in fast_q:
                        try:
                            self.handle_telegram_command(bot, c_txt)
                        except Exception as exc:
                            from lego_core import log, sanitize_secret
                            log.warning('[FAST_5MIN] Ошибка команды %s: %s', c_txt, sanitize_secret(str(exc)))
                else:
                    save_state(st)
        except RuntimeError:
            pass
        except Exception as exc:
            from lego_core import log, sanitize_secret
            log.warning('[FAST_5MIN] Пропуск опроса команд: %s', sanitize_secret(str(exc)))
        return sent
    def maybe_auto_finalize_today(self, bot: TelegramBotClient) -> bool:
        now = datetime.now().astimezone()
        if not _is_evening_finalize_window(now, self.cfg.day_journal_evening_hour, self.cfg.day_cutoff_hour):
            return False
        logical_day = (now - timedelta(hours=self.cfg.day_cutoff_hour)).date()
        day_iso = logical_day.isoformat()
        note_path = self.cfg.daily_dir / f"{logical_day.strftime(self.cfg.date_format)}.md"
        if not note_path.exists():
            return False
        raw = note_path.read_text(encoding="utf-8-sig", errors="ignore")
        if "### Итоги и мысли" not in raw:
            return False
        cur_digest = _day_content_digest(raw)
        st = load_state()
        digests = dict(st.get("finalized_day_digests") or {})
        if digests.get(day_iso) == cur_digest:
            return False
        # CONCIERGE_STORM_GUARD_V2: pre-check пауз до lock + cooldown строго ВНУТРИ lock
        try:
            from bricks.token_optimizer import all_gemini_models_paused, claim_auto_task_slot, clear_auto_task_cooldown
            if all_gemini_models_paused(self.cfg):
                return False
        except Exception:
            claim_auto_task_slot = None
            clear_auto_task_cooldown = None
        try:
            with SingleInstanceLock(LOCK_FILE):
                _slot_key = f'finalize_{day_iso}'
                if callable(claim_auto_task_slot) and not claim_auto_task_slot(_slot_key, cooldown_sec=1800):
                    return False
                ok = self.run_finalize_day(logical_day, bot=bot, force_tg=False)
                if ok and callable(clear_auto_task_cooldown):
                    try:
                        clear_auto_task_cooldown(_slot_key)
                    except Exception:
                        pass
                if ok:
                    st2 = load_state()
                    days = list(st2.get("finalized_days") or [])
                    if day_iso not in days:
                        days.append(day_iso)
                    st2["finalized_days"] = days[-30:]
                    d2 = dict(st2.get("finalized_day_digests") or {})
                    d2[day_iso] = cur_digest
                    for old_k in sorted(d2.keys())[:-30]:
                        d2.pop(old_k, None)
                    st2["finalized_day_digests"] = d2
                    save_state(st2)
                return ok
        except RuntimeError:
            return False

    def run_finalize_day(self, target_day: date, bot: TelegramBotClient | None = None, force_tg: bool = False) -> bool:
        day_str = target_day.strftime(self.cfg.date_format)
        note_path = self.cfg.daily_dir / f"{day_str}.md"
        if not note_path.exists():
            msg = f"⚠️ Заметка дня {day_str} не найдена - нечего оформлять в журнал."
            log.warning(msg)
            if bot and self.cfg.allowed_chat_id:
                bot.send_message(self.cfg.allowed_chat_id, msg)
            return False

        vindex, prompts = self._build_index_and_prompts()
        linker = self._make_linker(vindex, prompts)
        raw_day = redact_passwords_only(strip_code_blocks(split_frontmatter(note_path.read_text(encoding="utf-8-sig", errors="ignore"))[1]))
        dei = calc_harada_dei(self.cfg, target_day)
        dei_line = f"Квадрат Харады: DEI {dei[2]}% ({dei[0]}/{dei[1]})." if dei else "Квадрат Харады: сегодня не заполнялся."

        vault_ctx = collect_second_brain_context(self.cfg, vindex, target_day, hint_text=raw_day[-2000:], days_back=2)
        sys_prompt = build_evening_journal_prompt(day_str, vault_ctx, prompts)
        gemini = create_gemini_client(self.cfg)
        out = self.dispatch(
            "audio_ai",
            call_gemini_structured,
            gemini,
            self.cfg,
            sys_prompt,
            [f"Полная карточка дня {day_str}.\n{dei_line}\n\nСодержимое дня:\n{raw_day}"],
            EveningJournalOutput,
        )
        journal_md = render_evening_journal_markdown(out, vindex, prompts.proper_nouns, linker=linker)
        self.dispatch("daily_writer", write_evening_journal, self.cfg, note_path, target_day, journal_md)
        quiet_now = is_quiet_hours()
        now_hhmm = datetime.now().astimezone().strftime("%H:%M")
        self.dispatch(
            "daily_writer",
            append_obsidian_notification,
            self.cfg,
            note_path,
            target_day,
            now_hhmm,
            f"оформлен «Журнал результатов дня» за {day_str}",
            None,
            quiet_now,
        )
        log.info("Вечерний журнал результатов дня за %s оформлен: %s", day_str, note_path)
        st_f = load_state()
        f_days = list(st_f.get("finalized_days") or [])
        if target_day.isoformat() not in f_days:
            f_days.append(target_day.isoformat())
            st_f["finalized_days"] = f_days[-30:]
        raw_after = note_path.read_text(encoding="utf-8-sig", errors="ignore")
        f_dig = dict(st_f.get("finalized_day_digests") or {})
        f_dig[target_day.isoformat()] = _day_content_digest(raw_after)
        st_f["finalized_day_digests"] = f_dig
        save_state(st_f)

        if bot and self.cfg.allowed_chat_id:
            preview = _strip_links_for_tg(journal_md)
            if len(preview) > 3700:
                preview = preview[:3680].rsplit("\n", 1)[0] + "\n…"
            dc_res = self.run_daily_changes(target_day=target_day, force=True) or {}
            dc_txt = str(dc_res.get("telegram_text") or "").strip()
            tg_msg = f"🌙 Вечерний журнал результатов за {day_str} оформлен (по темам и убыванию важности, без дублей):\n\n{preview}" + (f"\n\n{dc_txt}" if dc_txt else "")
            bot.send_message(self.cfg.allowed_chat_id, tg_msg, disable_notification=bool(quiet_now))
        return True

    def handle_telegram_command(self, bot: TelegramBotClient, cmd_text: str) -> None:
        chat_id = self.cfg.allowed_chat_id
        if chat_id is None:
            return
        # CONCIERGE_NAV_CMD_TRANSLATE_V1: гарантированный перевод текста кнопок меню до разбора /команды
        if cmd_text and not str(cmd_text).strip().startswith("/"):
            try:
                from bricks.tg_nav_menu import translate_incoming_text_to_command
                _mapped_cmd = translate_incoming_text_to_command(str(cmd_text))
                if _mapped_cmd:
                    cmd_text = _mapped_cmd
            except Exception as _tr_exc:
                log.warning("[NAV_MENU] Ошибка перевода команды: %s", _tr_exc)
        parts = cmd_text.strip().split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        try:
            from bricks.tg_commands_ext import handle_extended_command
            ext_reply = handle_extended_command(cmd_text)
            if ext_reply is not None:
                bot.send_message(chat_id, ext_reply)
                return
        except Exception as exc:
            from lego_core import log, sanitize_secret
            log.warning("[TG_EXT] Ошибка команды %s: %s", cmd, sanitize_secret(str(exc)))
            bot.send_message(chat_id, f"Ошибка выполнения {cmd}: {sanitize_secret(str(exc))}")
            return

        if cmd == "/help":
            bot.send_message(
                chat_id,
                "🧭 Команды консьержа LEGO v9.1:\n"
                "/status - состояние всех 13 кубиков, DEI Харады и очереди\n"
                "/prompts - проверка синхронизации системных инструкций\n"
                "/security - аудит безопасности связки Telegram\n"
                "/reminders - расписание на сегодня и завтра\n"
                "/control - задачи на контроле (🟥 К) и отложенные (⏸️)\n"
                "/close_day [дд.мм.гггг] - вечерняя сборка Журнала результатов дня по темам и важности\n"
                "/week [дд.мм.гггг] - анализ недели\n"
                "/month [дд.мм.гггг] - анализ месяца\n"
                "/year [гггг] - анализ года\n"
                "/car_audit - полный разбор истории и таблиц машины из дневников\n"
                "/people_audit - сбор и обобщение досье по персонажам в формате дерева\n"
                "/find <запрос> - поиск адреса, телефона или данных о персонаже в Obsidian\n"
                "/finance - обновить Финансовый учет, подушку безопасности и цели SMART\n"
                "/daily_changes - обновить и показать сводку всех изменений за сегодня\n"
                "/fssp_audit - обновить реестр исполнительных производств (ФССП)\n"
                "/answer <вопрос> - исчерпывающий ответ и аналитика (Obsidian + веб-поиск + пробелы)\n"
                "/sunday_report - воскресный отчет по целям недели и финансам\n"
                "/hygiene - аудит структуры Obsidian Vault\n"
                "/car - состояние машины, ТО и открытые работы (автомеханик)\n"
                "/fuel [month|year] - аналитика бензина, пробега и затрат\n"
                "/fin [week|month|year] - финансы за неделю, месяц или год\n"
                "/legal - правовые/судебные дела, ФССП и контроль сроков\n"
                "/house - статус строительства дома и критическая цепочка\n"
                "/car_cost [год|all] - полный учет затрат на авто (бензин + сервис)\n"
                "/kaizen - скорость выполнения задач и кладбище отложенных\n"
                "/kpi - единый дайджест по всем сферам за неделю\n"
                "/fssp - статус и верхний реестр ФССП (0 запросов Gemini)\n"
                "/sav - последние показания счетчиков по Савчука (0 запросов Gemini)\n"
                "/quota - статус квот и пауз Gemini (Circuit Breaker)\n"
                "/mem <вопрос> - поиск в памяти Hindsight + Honcho\n"
                "/sync_mem [папки] - догрузить измененные заметки в Hindsight\n"
                "/director [ответ] - активный штаб (контроль, хвосты, решения, диалог)\n"
                "/reply <текст> - ответ в диалог штаба с фиксацией обязательства\n"
                "/road [утро/вечер] - протокол дорожного совещания за рулем\n"
                "/house_mode [мороз/зима/тепло] - умный Гант Дома к 01.08.2029\n"
                "/close_goal <код> <разбор> - закрытие цели с обоснованием (#причина/...)\n"
                "/audit_b [заметка/текст] - изолированный аудит Контура Б (Gemini + PAL)\n"
                "/biz [модуль/запрос] - Бизнес-Архитектор v4.2 (router/goal/unit/diha + PAL)\n"
                "/audit_v4 - статус 5 ИИ-агентов Архитектора и метрик аудита\n"
                "/debt [физ/фссп сумма] - сводка и корректировка долгов (0% кредитов)",
            )
            return

        if cmd == "/prompts":
            _, prompts = self._build_index_and_prompts()
            loaded_blocks: list[str] = []
            if prompts.global_system:
                loaded_blocks.append("общие правила")
            if prompts.audio_transcription_prompt:
                loaded_blocks.append("транскрибирование аудио и медиа")
            if prompts.daily_prompt:
                loaded_blocks.append("вечерняя рефлексия")
            if prompts.review_prompt:
                loaded_blocks.append("каскадные анализы")
            if prompts.document_actions_prompt:
                loaded_blocks.append("действия по документам")
            if prompts.link_blacklist or prompts.proper_nouns:
                loaded_blocks.append("фильтры ссылок и типографики")
            summary = ", ".join(loaded_blocks) if loaded_blocks else "разделы не заполнены"
            action = (
                "создан базовый шаблон инструкций в Obsidian и проверена его структура"
                if prompts.created
                else "сверены и синхронизированы актуальные инструкции из Obsidian без изменения заметок"
            )
            bot.send_message(
                chat_id,
                "🧩 Итог синхронизации системных инструкций:\n"
                f"– действие: {action}\n"
                f"– обобщение: активны разделы ({summary})\n"
                f"– синхронизация с рабочей функцией: 100% из Obsidian (версия {prompts.content_sha256})\n"
                "– сообщения в очереди: эта команда их не разбирала, обработка идет основным циклом",
            )
            return

        if cmd == "/security":
            sec = bot.audit_security(self.cfg)
            st = load_state()
            lock_s = "защищен" if sec["private_lock_ok"] else "ТРЕБУЕТ НАСТРОЙКИ"
            wh_s = "чисто" if sec["webhook_ok"] else "ОБНАРУЖЕН КОНФЛИКТ"
            grp_s = "ОТКРЫТО - отключите /setjoingroups" if sec["can_join_groups"] else "запрещено"
            blk_cnt = st.get("security_blocked", 0)
            issues_txt = "; ".join(sec["issues"]) if sec["issues"] else "нарушений не обнаружено"
            bot.send_message(
                chat_id,
                "🛡️ Аудит безопасности связки Telegram:\n"
                f"– личный контур (private + user_id): {lock_s}\n"
                f"– webhook: {wh_s}\n"
                f"– добавление в группы (BotFather): {grp_s}\n"
                f"– заблокировано чужих обращений: {blk_cnt}\n"
                f"– итог: {issues_txt}",
            )
            return

        if cmd == "/reminders":
            vindex, _ = self._build_index_and_prompts()
            self.dispatch('reminder_engine', export_and_sync_schedule, self.cfg, vindex)
            for part_msg in format_daily_telegram_digest(self.cfg, vindex):
                bot.send_message(chat_id, part_msg)
            return

        # CONCIERGE_DEBT_AND_FIN_HOOK_V1: команда /debt (сводка и корректировка обязательств + автообновление дашборда)
        # CONCIERGE_LEGO24_V41: полноценный LEGO self.dispatch (ON/OFF) + активный диалог (/director, /reply) + Контур Б (/audit_b)
        # CONCIERGE_TG_NAV_MENU_V1: кнопочное меню по 6 категориям (кубик LEGO #26, 0 запросов Gemini)
        # CONCIERGE_OBS_VIEW_V2: прямые срезы из реальных заметок Obsidian (0 запросов Gemini)
        if cmd == "/obs_view":
            from bricks.tg_nav_menu import render_obsidian_view
            vindex, _ = self._build_index_and_prompts()
            _ov_txt = self.dispatch("tg_nav_menu", render_obsidian_view, self.cfg, vindex, arg)
            bot.send_message(chat_id, str(_ov_txt or "Срез недоступен")[:3900])
            return

        if cmd in ("/menu", "/меню", "/start"):
            from bricks.tg_nav_menu import handle_menu_command
            _m_res = self.dispatch("tg_nav_menu", handle_menu_command, arg)
            if not _m_res:
                bot.send_message(chat_id, "Кубик tg_nav_menu отключен в настройках LEGO.")
            else:
                _m_txt, _m_kb = _m_res
                bot.send_message(chat_id, _m_txt, reply_markup=_m_kb)
            return

        if cmd in ("/director", "/brief", "/штаб"):
            from bricks.active_director_v4 import build_active_dialogue_brief, handle_director_dialogue_reply
            vindex, _ = self._build_index_and_prompts()
            if arg.strip():
                _d_txt = self.dispatch("active_director_v4", handle_director_dialogue_reply, self.cfg, vindex, arg)
            else:
                _d_txt = self.dispatch("active_director_v4", build_active_dialogue_brief, self.cfg, vindex)
            bot.send_message(chat_id, str(_d_txt)[:3900] if _d_txt else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        if cmd in ("/reply", "/ответ", "/dialog"):
            from bricks.active_director_v4 import handle_director_dialogue_reply
            vindex, _ = self._build_index_and_prompts()
            _r_txt = self.dispatch("active_director_v4", handle_director_dialogue_reply, self.cfg, vindex, arg)
            bot.send_message(chat_id, str(_r_txt)[:3900] if _r_txt else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        if cmd in ("/road", "/дорога"):
            from bricks.active_director_v4 import build_road_meeting_brief
            vindex, _ = self._build_index_and_prompts()
            _road_txt = self.dispatch("active_director_v4", build_road_meeting_brief, self.cfg, vindex, arg)
            bot.send_message(chat_id, str(_road_txt)[:3900] if _road_txt else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        if cmd in ("/house_mode", "/дом_режим"):
            from bricks.active_director_v4 import set_and_render_house_mode
            vindex, _ = self._build_index_and_prompts()
            _hm_res = self.dispatch("active_director_v4", set_and_render_house_mode, self.cfg, vindex, arg)
            bot.send_message(chat_id, str(_hm_res[1])[:3900] if _hm_res else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        if cmd == "/close_goal":
            from bricks.active_director_v4 import record_goal_closure
            vindex, _ = self._build_index_and_prompts()
            _parts_cg = arg.strip().split(None, 1)
            _rc = _parts_cg[0] if _parts_cg else ""
            _det = _parts_cg[1] if len(_parts_cg) > 1 else ""
            _cg_res = self.dispatch("active_director_v4", record_goal_closure, self.cfg, vindex, _rc, _det)
            bot.send_message(chat_id, str(_cg_res[1])[:3900] if _cg_res else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        if cmd in ("/audit_v4", "/architect"):
            from bricks.active_director_v4 import build_architect_orchestration_status
            _st_txt = self.dispatch("active_director_v4", build_architect_orchestration_status)
            bot.send_message(chat_id, str(_st_txt)[:3900] if _st_txt else "Кубик active_director_v4 отключен в настройках LEGO.")
            return

        # CONCIERGE_BIZ_ARCHITECT_V42: Бизнес-Архитектор v4.2 (кубик LEGO #25 + честный ON/OFF для Контура Б)
        if cmd in ("/biz", "/бизнес"):
            from bricks.business_architect import run_biz_command
            vindex, _ = self._build_index_and_prompts()
            _b_first = arg.strip().split()[0].lower() if arg.strip() else "status"
            if _b_first not in ("status", "статус", "help", "помощь", "projects", "проекты", "list", "use", "project", "проект", "switch"):
                bot.send_message(chat_id, "🏛️ Запускаю Бизнес-Архитектор v4.2 (Gemini + строгий PAL + RFC 6902 + Контур Б)...")
            _b_specs = next((v for v in vars(self).values() if isinstance(v, dict) and "critical_auditor" in v), {})
            _cb_spec = _b_specs.get("critical_auditor") if isinstance(_b_specs, dict) else None
            _cb_on = bool(getattr(_cb_spec, "enabled", True)) if _cb_spec is not None else True
            _biz_res = self.dispatch("business_architect", run_biz_command, self.cfg, vindex, arg, False, _cb_on)
            if not _biz_res:
                bot.send_message(chat_id, "Кубик business_architect отключен в настройках LEGO.")
            else:
                bot.send_message(chat_id, str(_biz_res.get("telegram_text") or "Готово")[:3900])
            return
        if cmd in ("/audit_b", "/контур_б", "/аудит_б"):
            from bricks.critical_auditor import run_isolated_contour_b_audit
            vindex, _ = self._build_index_and_prompts()
            bot.send_message(chat_id, "🛡️ Запускаю изолированный аудит Контура Б (v4.1) на текущем Gemini API...")
            _ab_res = self.dispatch("critical_auditor", run_isolated_contour_b_audit, self.cfg, vindex, arg)
            if not _ab_res:
                bot.send_message(chat_id, "Кубик critical_auditor отключен в настройках LEGO.")
            else:
                bot.send_message(chat_id, str(_ab_res.get("telegram_text") or "Аудит завершен")[:3900])
            return

        if cmd == "/debt":
            from bricks.finance_periods_and_debts import apply_operator_debt_command, refresh_finance_dashboard_offline
            vindex, _ = self._build_index_and_prompts()
            _debt_res = self.dispatch("finance_periods_and_debts", apply_operator_debt_command, self.cfg, vindex, arg)
            if not _debt_res:
                bot.send_message(chat_id, "Кубик finance_periods_and_debts отключен в настройках LEGO.")
                return
            _ok_d, _msg_d = _debt_res
            if _ok_d and arg.strip():
                try:
                    self.dispatch("finance_periods_and_debts", refresh_finance_dashboard_offline, self.cfg, vindex)
                except Exception as _rf_exc:
                    log.warning("[DEBT] Ошибка обновления дашборда Финансовый учет: %s", _rf_exc)
            bot.send_message(chat_id, str(_msg_d)[:3900])
            return
        if cmd == "/uncontrol":
            from bricks.task_lifecycle import remove_control_by_operator_command
            vindex, _ = self._build_index_and_prompts()
            _ok_u, _msg_u = remove_control_by_operator_command(self.cfg, vindex, arg)
            bot.send_message(chat_id, _msg_u[:3900])
            return

        if cmd == "/control":
            vindex, _ = self._build_index_and_prompts()
            ensure_control_registry(self.cfg, vindex)
            c_items, p_items = load_control_and_paused(self.cfg, vindex)
            parts_out: list[str] = []
            if c_items:
                parts_out.append("🟥 К Задачи на контроле:\n" + "\n".join(f"– {_strip_links_for_tg(it.title)}" + (f" ({_strip_links_for_tg(it.sub_notes[-1])})" if it.sub_notes else "") for it in c_items))
            else:
                parts_out.append("🟥 К Задачи на контроле:\n– список пуст")
            if p_items:
                parts_out.append("⏸️ Отложенные задачи:\n" + "\n".join(f"– {_strip_links_for_tg(it.title)}" + (f" ({_strip_links_for_tg(it.sub_notes[-1])})" if it.sub_notes else "") for it in p_items))
            else:
                parts_out.append("⏸️ Отложенные задачи:\n– список пуст")
            bot.send_message(chat_id, "\n\n".join(parts_out))
            return

        if cmd == "/close_day":
            try:
                ref_dt = self._parse_cmd_date("day", arg)
            except ValueError:
                bot.send_message(chat_id, f"⚠️ Неверный формат даты '{arg}'. Используйте дд.мм.гггг.")
                return
            bot.send_message(chat_id, f"⏳ Собираю вечерний «Журнал результатов дня» за {ref_dt.strftime(self.cfg.date_format)}...")
            self.run_finalize_day(ref_dt, bot=bot, force_tg=True)
            return

        if cmd == "/status":
            vindex, prompts = self._build_index_and_prompts()
            dei = calc_harada_dei(self.cfg, date.today())
            st = load_state()
            dei_s = f"{dei[2]}% ({dei[0]}/{dei[1]})" if dei else "не запущен"
            bot.send_message(
                chat_id,
                f"🧭 Статус платформы LEGO v9.1:\n"
                f"– режим приема: {self.cfg.ingest_mode}\n"
                f"– заметок в индексе: {vindex.total_indexed} (паролей в карантине: {vindex.quarantined_count}, blacklist: {len(prompts.link_blacklist)})\n"
                f"– Харада сегодня: {dei_s}\n"
                f"– в буфере: {len(st['pending'])} | заблокировано чужих: {st.get('security_blocked', 0)}\n"
                f"– кубики ({len(self.registry)}): {', '.join(self.list_bricks())}",
            )
            return

        if cmd == "/car_audit":
            bot.send_message(chat_id, "⏳ Запускаю полный анализ данных по машине из дневников...")
            res = self.run_car_audit(apply=True)
            if res and not res.get("had_errors"):
                t_lines = [
                    f"– {Path(v['path']).name}: {v['orig_entries']} -> {v['new_entries']} записей (таблиц: {v['tables_count']}, +{v['table_rows_added']} строк)"
                    for v in (res.get("targets") or {}).values()
                ]
                bot.send_message(chat_id, "✅ Аудит машины завершен:\n" + "\n".join(t_lines))
            else:
                bot.send_message(chat_id, "⚠️ Аудит машины завершен с ошибками или Stop-Loss (детали в C:\\ObsidianSync\\handoff\\car_audit_report.md).")
            return

        if cmd == "/people_audit":
            bot.send_message(chat_id, "⏳ Запускаю сбор и обобщение данных по персонажам...")
            res = self.run_people_audit(apply=True, person_filter=arg)
            if res and not res.get("had_errors"):
                bot.send_message(chat_id, f"✅ Аудит персонажей завершен: обновлено {res.get('updated_count', 0)} из {res.get('total_active', 0)} карточек.")
            else:
                bot.send_message(chat_id, "⚠️ Аудит персонажей завершен с замечаниями (детали в C:\\ObsidianSync\\handoff\\people_audit_report.md).")
            return

        if cmd in ("/answer", "/analyze"):
            if not arg:
                bot.send_message(chat_id, "Укажите вопрос или тему, например: /answer анализ вопросов по ПЗГО")
                return
            bot.send_message(chat_id, "⏳ Провожу глубокий анализ (Obsidian + внешний поиск)...")
            res = self.run_deep_answer(query=arg, enable_web=True, write_to_day=date.today())
            if res and res.get("telegram_markdown"):
                bot.send_message(chat_id, str(res["telegram_markdown"])[:3900])
            else:
                bot.send_message(chat_id, "⚠️ Не удалось подготовить ответ (детали в sync.log).")
            return

        if cmd == "/fssp_audit":
            bot.send_message(chat_id, "⏳ Обновляю реестр исполнительных производств (ФССП)...")
            res = self.run_fssp_audit(apply=True)
            if res and not res.get("had_errors"):
                bot.send_message(chat_id, str(res.get("summary") or "✅ Реестр ИП обновлён.")[:3900])
            else:
                bot.send_message(chat_id, "⚠️ Ошибка обновления реестра ИП (детали в sync.log).")
            return

        if cmd in ("/daily_changes", "/changes"):
            ref_d = self._parse_cmd_date("day", arg) if arg else None
            res = self.run_daily_changes(target_day=ref_d, force=True) or {}
            bot.send_message(chat_id, str(res.get("telegram_text") or "✅ Сводка изменений дня обновлена в Obsidian.")[:3900])
            return

        if cmd == "/finance":
            bot.send_message(chat_id, "⏳ Обновляю Финансовый учет (13 категорий, 50/30/20, подушка и цели SMART)...")
            res = self.run_finance_audit(apply=True)
            if res and not res.get("had_errors"):
                bot.send_message(chat_id, str(res.get("telegram_summary") or "✅ Финансовый учет обновлен.")[:3900])
            else:
                bot.send_message(chat_id, "⚠️ Ошибка обновления Финансового учета (детали в sync.log).")
            return

        if cmd == "/sunday_report":
            bot.send_message(chat_id, "⏳ Собираю воскресный отчет (цели недели + финансовый отчет)...")
            self.run_sunday_weekly_report(ref_date=date.today(), bot=bot, send_tg=True)
            return

        if cmd in ("/find", "/info", "/who"):
            if not arg:
                bot.send_message(chat_id, "Укажите запрос после команды, например: /find телефон Олега")
                return
            vindex, _ = self._build_index_and_prompts()
            ans = self.dispatch("vault_query", answer_vault_query, self.cfg, vindex, arg) or "🤷🏼‍♀️Информации нет."
            bot.send_message(chat_id, ans)
            return

        if cmd == "/hygiene":
            rep = self.dispatch("vault_hygiene", run_vault_hygiene, self.cfg, apply=False)
            if rep is not None:
                root_cnt = len(rep["safe_move"]) + len(rep["empty_root_dup"]) + len(rep["empty_daily_dup"]) + len(rep["collisions"])
                bot.send_message(
                    chat_id,
                    f"🧹 Аудит Obsidian Vault:\n"
                    f"– дат в корне: {root_cnt} (коллизий: {len(rep['collisions'])})\n"
                    f"– дублей имен: {len(rep['dup_stems'])}\n"
                    f"– длинных путей (>220): {len(rep['long_paths'])}\n"
                    f"– файлов паролей: {len(rep['unencrypted_passwords'])}",
                )
            return

        if cmd in ("/week", "/month", "/year"):
            period = cmd.lstrip("/")
            try:
                ref_dt = self._parse_cmd_date(period, arg)
            except ValueError:
                bot.send_message(chat_id, f"⚠️ Неверный формат даты '{arg}'. Используйте дд.мм.гггг или гггг.")
                return
            bot.send_message(chat_id, f"⏳ Запускаю анализ '{period}' на дату {ref_dt.strftime(self.cfg.date_format)}...")
            vindex, prompts = self._build_index_and_prompts()
            out_path = self.dispatch("review_engine", run_periodic_review, self.cfg, vindex, period, ref_dt, prompts)
            if out_path:
                bot.send_message(chat_id, f"✅ Готово! Анализ сохранен в: {out_path.relative_to(self.cfg.vault_root)}")
            else:
                bot.send_message(chat_id, "⚠️ Не удалось сформировать анализ (детали в C:\\ObsidianSync\\sync.log).")

    def _process_pending_commands(self, bot: TelegramBotClient, state: dict) -> None:
        cmds = list(state.get("commands") or [])
        if not cmds:
            return
        state["commands"] = []
        save_state(state)
        for cmd_text in cmds:
            try:
                self.handle_telegram_command(bot, cmd_text)
            except Exception as exc:
                log.error("[PLATFORM] Ошибка команды '%s': %s", cmd_text, sanitize_secret(str(exc), self.cfg.bot_token))

    def run_selftest(self) -> None:
        assert clean_typography("Тест \u2014 раз" + ":" + ": два") == "Тест - раз: два"
        assert enforce_lowercase_after_colon("[[ПЗГО]]: Изучить и В срок") == "[[ПЗГО]]: изучить и В срок"
        assert enforce_lowercase_after_colon("[[Дом]]: В подвале пол") == "[[Дом]]: в подвале пол"
        assert CHECKBOX_PREFIX_RE.sub("", "- [ ] шаг") == "шаг"
        tpl = render_daily_template(self.cfg, date.today())
        assert "Вечерняя рефлексия" in tpl and "{{date:YYYY-MM-DD}}" not in tpl
        vindex, prompts = self._build_index_and_prompts()
        assert vindex.reconcile_wikilinks("[[Выдуманная Ветка 99999]]") == "Выдуманная Ветка 99999"
        assert vindex.reconcile_wikilinks("[[Отношения и Окружение]]") == "Отношения и Окружение"
        assert vindex.reconcile_wikilinks("[[28.11.2026]]") == "[[28.11.2026]]"
        dei = calc_harada_dei(self.cfg, date.today())
        hyg = self.dispatch("vault_hygiene", run_vault_hygiene, self.cfg, apply=False) or {}
        root_dates = sum(len(hyg.get(k, [])) for k in ("safe_move", "empty_root_dup", "empty_daily_dup", "collisions"))
        log.info(
            "SELFTEST v9.1 OK: кубики(%d)=[%s] | заметок=%d (паролей=%d, blacklist=%d) | промпты=%s | FFmpeg=%s | Харада=%s | дат в корне=%d",
            len(self.registry), ", ".join(self.list_bricks()), vindex.total_indexed, vindex.quarantined_count,
            len(prompts.link_blacklist), prompts.source_path.name if prompts.source_path else "НЕТ",
            "OK" if find_tool("ffmpeg") else "НЕТ",
            f"{dei[2]}%" if dei else "не создан", root_dates,
        )

    def run_check(self, bot: TelegramBotClient, ping: bool = False) -> None:
        me = bot.request("getMe")
        vindex, prompts = self._build_index_and_prompts()
        state = load_state()
        waiting = peek_waiting_count(bot, self.cfg, state)
        log.info(
            "Платформа LEGO v9.1 | Бот @%s | режим=%s | заметок=%d | промпты=%s | pending=%d | ожидают=%d",
            me.get("username"), self.cfg.ingest_mode, vindex.total_indexed,
            prompts.source_path.name if prompts.source_path else "НЕТ", len(state["pending"]), waiting,
        )
        log.info("Кубики: %s", ", ".join(self.list_bricks()))
        sec = bot.audit_security(self.cfg)
        if sec["issues"]:
            log.warning("Безопасность Telegram (замечания): %s", "; ".join(sec["issues"]))
        else:
            log.info("Безопасность Telegram: OK (private+user_id, webhook чист, группы запрещены)")
        try:
            g_chk = create_gemini_client(self.cfg, timeout_ms=30_000)
            g_chk.models.get(model=self.cfg.gemini_model)
            log.info("Gemini API (%s): OK", self.cfg.gemini_model)
        except Exception as exc:
            log.warning("Gemini API недоступен: %s", sanitize_secret(str(exc)))
        if ping and self.cfg.allowed_chat_id:
            bot.send_message(self.cfg.allowed_chat_id, f"✅ Платформа LEGO v9.1 активна: заметок {vindex.total_indexed}, в очереди {waiting}.")

    def run_dry_run(self, bot: TelegramBotClient) -> None:
        if self.cfg.allowed_chat_id is None:
            log.error("Сначала выполните --setup.")
            return
        state = load_state()
        preview = list(state["pending"])
        if self.cfg.ingest_mode == "telegram":
            seen = set(state["seen_update_ids"])
            offset = (state["last_update_id"] + 1) if state["last_update_id"] else None
            for upd in bot.get_updates(offset=offset, timeout=0, limit=100):
                uid, msg = int(upd["update_id"]), upd.get("message")
                if uid in seen or not msg or int(msg["chat"]["id"]) != self.cfg.allowed_chat_id:
                    continue
                item = parse_telegram_message(uid, msg, self.cfg)
                if item:
                    preview.append(item)
        log.info("=== DRY-RUN (%s): к обработке=%d ===", self.cfg.ingest_mode, len(preview))
        for it in sorted(preview, key=lambda x: x["update_id"]):
            log.info("  [%s %s] upd=%d %s", it["logical_day"], it["time_str"], it["update_id"], (it.get("text") or "[медиа]")[:60])

    def run_replay_text(self, sample_text: str) -> None:
        vindex, prompts = self._build_index_and_prompts()
        today = date.today()
        safe_in = redact_passwords_only(sample_text)
        routes, _ = select_routes_for_context(self.cfg, vindex, parse_domain_routes(prompts.domain_routes), hint_text=safe_in)
        extra = [format_domain_routes_for_prompt(self.cfg, vindex, routes)]
        prompt = build_daily_prompt(collect_second_brain_context(self.cfg, vindex, today, hint_text=safe_in), prompts, extra_context_blocks=extra)
        g_rep = create_gemini_client(self.cfg)
        out = call_gemini_structured(g_rep, self.cfg, prompt, [f"Дата: {today.strftime(self.cfg.date_format)}.\n{safe_in}"], ReflectionOutput)
        linker = self._make_linker(vindex, prompts)
        norm_data = normalize_reflection_output(out, vindex, prompts.proper_nouns, self.cfg.date_format, linker=linker)
        print("\n=== ПРОБНЫЙ РЕНДЕР v9.1 (без записи в файлы) ===\n")
        if out.completed_items:
            print("[Автоотметка [x]]:", [c.model_dump() for c in out.completed_items], "\n")
        if out.domain_entries:
            print("[Профильные заметки]:", [d.model_dump() for d in out.domain_entries], "\n")
        print(render_reflection_blocks(norm_data))

    def run_setup(self, bot: TelegramBotClient) -> None:
        if self.cfg.allowed_chat_id is not None:
            self.run_check(bot, ping=True)
            return
        updates = bot.get_updates(timeout=0, limit=100)
        chat_id, max_uid = None, 0
        for u in updates:
            max_uid = max(max_uid, int(u["update_id"]))
            m = u.get("message")
            if m and m.get("chat", {}).get("type") == "private":
                chat_id = int(m["chat"]["id"])
        if chat_id is None:
            raise RuntimeError("Отправьте боту 'Привет' в Telegram и повторите --setup.")
        save_chat_id_to_env(chat_id)
        bot.get_updates(offset=max_uid + 1, timeout=0, limit=1)
        st = load_state()
        st["last_update_id"] = max(st["last_update_id"], max_uid)
        save_state(st)
        bot.send_message(chat_id, "✅ Платформа LEGO v9.1 подключена! Напишите /help для списка команд.")

    def run_review(self, period: str, ref_date: date) -> Path | None:
        vindex, prompts = self._build_index_and_prompts()
        return self.dispatch("review_engine", run_periodic_review, self.cfg, vindex, period, ref_date, prompts)

    def run_car_audit(self, apply: bool = False, since: date | None = None, reset_cache: bool = False) -> dict | None:
        vindex, prompts = self._build_index_and_prompts()
        return self.dispatch("car_audit", exec_car_audit, self.cfg, vindex, prompts, apply, since, reset_cache)

    def run_people_audit(self, apply: bool = False, person_filter: str = "", reset_cache: bool = False) -> dict | None:
        vindex, prompts = self._build_index_and_prompts()
        return self.dispatch("people_audit", exec_people_audit, self.cfg, vindex, prompts, apply, person_filter, reset_cache)

    def run_deep_answer(
        self,
        query: str = "",
        media_paths: list[Path] | None = None,
        extra_text: str = "",
        enable_web: bool = True,
        write_to_day: date | None = None,
    ) -> dict | None:
        vindex, prompts = self._build_index_and_prompts()
        media_parts: list = []
        for mp in (media_paths or []):
            if not mp.exists():
                continue
            ext = mp.suffix.lower()
            if ext in (".jpg", ".jpeg", ".png", ".webp"):
                mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
                media_parts.append(f"Фото ({mp.name}):")
                media_parts.append(types.Part.from_bytes(data=mp.read_bytes(), mime_type=mime))
            elif ext == ".pdf":
                media_parts.append(f"PDF ({mp.name}):")
                media_parts.append(types.Part.from_bytes(data=mp.read_bytes(), mime_type="application/pdf"))
            elif ext in (".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav"):
                b, mime, _ = preprocess_audio(mp, "audio/ogg")
                media_parts.append(f"Аудио ({mp.name}):")
                media_parts.append(types.Part.from_bytes(data=b, mime_type=mime))
            elif ext in (".txt", ".md", ".csv", ".json"):
                media_parts.append(f"Файл ({mp.name}):\n" + redact_passwords_only(mp.read_text(encoding="utf-8-sig", errors="replace")[:14000]))
        res = self.dispatch("deep_answer", exec_deep_answer, self.cfg, vindex, prompts, query, media_parts, extra_text, enable_web, write_to_day)
        if res and write_to_day is not None and res.get("obsidian_markdown"):
            note_p = self.cfg.daily_dir / f"{write_to_day.strftime(self.cfg.date_format)}.md"
            self.dispatch("daily_writer", write_deep_answer_section, self.cfg, note_p, write_to_day, str(res["obsidian_markdown"]))
        return res

    def run_fssp_audit(self, apply: bool = False, since: date | None = None, reset_cache: bool = False, offline: bool = False) -> dict | None:
        vindex, prompts = self._build_index_and_prompts()
        return self.dispatch("fssp_audit", exec_fssp_audit, self.cfg, vindex, prompts, apply, since, reset_cache, None, offline)

    def run_daily_changes(self, target_day: date | None = None, force: bool = False) -> dict | None:
        vindex, _ = self._build_index_and_prompts()
        return self.dispatch("daily_changes", exec_daily_changes, self.cfg, vindex, target_day, force)

    def run_finance_audit(self, apply: bool = False, since: date | None = None, reset_cache: bool = False) -> dict | None:
        vindex, _ = self._build_index_and_prompts()
        return self.dispatch("finance_engine", exec_finance_audit, self.cfg, vindex, apply, since, reset_cache)

    def run_sunday_weekly_report(self, ref_date: date | None = None, bot: TelegramBotClient | None = None, send_tg: bool = True, suppress_fail_tg: bool = False) -> dict:
        target_dt = ref_date if ref_date is not None else date.today()
        vindex, prompts = self._build_index_and_prompts()
        fin_res = self.dispatch("finance_engine", exec_finance_audit, self.cfg, vindex, False, None, False, target_dt) or {}
        rev_path = self.dispatch("review_engine", run_periodic_review, self.cfg, vindex, "week", target_dt, prompts)
        fin_tg = str(fin_res.get("telegram_summary") or "")
        rev_blocks: list[str] = []
        if rev_path and rev_path.exists():
            rev_raw = rev_path.read_text(encoding="utf-8-sig", errors="ignore")
            for sec_name, label in (("Прогресс движения", "📈 Приблизило к целям"), ("Главные победы", "🏆 Победы недели"), ("Отвлечения и узкие места", "⚠️ Отдалило от целей")):
                m_s = re.search(rf"^###[ \t]+.*{re.escape(sec_name)}.*\n([\s\S]*?)(?=^###[ \t]+|\Z)", rev_raw, flags=re.MULTILINE | re.IGNORECASE)
                if m_s and m_s.group(1).strip():
                    clean_b = _strip_links_for_tg(m_s.group(1).strip())
                    rev_blocks.append(f"{label}:\n{clean_b[:900]}")
            # Вписываем финансовую сводку недели в конец файла анализа недели
            if fin_tg and "Финансовый отчет за неделю" not in rev_raw:
                from lego_core import atomic_write_text, backup_file
                backup_file(rev_path, tag="week_fin")
                atomic_write_text(rev_path, rev_raw.rstrip() + "\n\n### 💰 Финансовый итог недели ([[Финансовый учет]])\n" + fin_tg + "\n")
        if rev_path and rev_path.exists():
            try:
                rel_rev = str(rev_path.relative_to(self.cfg.vault_root))
            except Exception:
                rel_rev = str(rev_path.name)
            if rev_blocks:
                week_msg = "Воскресный стратегический отчет за неделю:\n\n" + "\n\n".join(rev_blocks) + f"\n\nФайл в Obsidian: {rel_rev}"
            else:
                week_msg = f"Воскресный стратегический отчет за неделю:\n\nАнализ недели сформирован в Obsidian: {rel_rev}"
        else:
            week_msg = "Воскресный отчет не сформирован: модуль анализа недели не получил ответ (проверьте /quota - возможно, активна пауза квоты Gemini). Файл в Obsidian не создан."
        _rev_created = bool(rev_path and rev_path.exists())
        if send_tg and bot and self.cfg.allowed_chat_id and (_rev_created or not suppress_fail_tg):
            if is_quiet_hours():
                st = load_state()
                self._enqueue_deferred_tg(st, week_msg)
                if fin_tg:
                    self._enqueue_deferred_tg(st, fin_tg)
            else:
                bot.send_message(self.cfg.allowed_chat_id, week_msg[:3900])
                if fin_tg:
                    bot.send_message(self.cfg.allowed_chat_id, fin_tg[:3900])
        return {"review_path": str(rev_path) if rev_path else "", "finance": fin_res}

    def maybe_close_previous_day_uncompleted(self) -> bool:
        now = datetime.now().astimezone()
        if now.hour < self.cfg.day_cutoff_hour:
            return False
        prev_day = now.date() - timedelta(days=1)
        prev_iso = prev_day.isoformat()
        st = load_state()
        closed = list(st.get("closed_uncompleted_days") or [])
        if prev_iso in closed:
            return False
        note_p = self.cfg.daily_dir / f"{prev_day.strftime(self.cfg.date_format)}.md"
        if not note_p.exists():
            return False
        try:
            with SingleInstanceLock(LOCK_FILE):
                vindex, _ = self._build_index_and_prompts()
                ok = self.dispatch("daily_writer", close_previous_day_uncompleted, self.cfg, vindex, prev_day)
                # UNIFIED_CONCIERGE_SYNC_V2: автоперенос невыполненных дел прошлых дней в Отложенные
                try:
                    from bricks.task_lifecycle import sync_uncompleted_to_paused
                    self.dispatch('task_lifecycle', sync_uncompleted_to_paused, self.cfg, vindex, prev_day + timedelta(days=1), 7, False)
                    # AUTO_FIN_PERIOD_CLOSE_V13: автономное 0-Gemini закрытие финансовых итогов недели (вс), месяца (посл. день) и года (31.12)
                    try:
                        from bricks.finance_periods_and_debts import close_financial_period_summaries
                        _cur_d = prev_day + timedelta(days=1)
                        if prev_day.weekday() == 6:
                            close_financial_period_summaries(self.cfg, vindex, "week", prev_day, dry_run=False)
                        if _cur_d.month != prev_day.month:
                            close_financial_period_summaries(self.cfg, vindex, "month", prev_day, dry_run=False)
                        if _cur_d.year != prev_day.year:
                            close_financial_period_summaries(self.cfg, vindex, "year", prev_day, dry_run=False)
                    except Exception as _fpc_exc:
                        log.warning("[AUTO_FIN_PERIOD] Ошибка автономного закрытия фин. периода: %s", _fpc_exc)
                except Exception as _ap_exc:
                    log.warning("[AUTO_PAUSED] Ошибка переноса невыполненных дел: %s", _ap_exc)
                if ok:
                    st2 = load_state()
                    cl2 = list(st2.get("closed_uncompleted_days") or [])
                    if prev_iso not in cl2:
                        cl2.append(prev_iso)
                    st2["closed_uncompleted_days"] = cl2[-60:]
                    save_state(st2)
                return bool(ok)
        except RuntimeError:
            return False

    def maybe_run_monthly_and_yearly_reviews(self, bot: TelegramBotClient) -> bool:
        import calendar
        now = datetime.now().astimezone()
        if is_quiet_hours(now):
            return False
        today = now.date()
        last_dom = calendar.monthrange(today.year, today.month)[1]
        # Месячный отчет: в последний день месяца после 20:45 ИЛИ догон 1-2 числа нового месяца за прошлый месяц
        m_target: date | None = None
        if today.day == last_dom and (now.hour > 20 or (now.hour == 20 and now.minute >= 45)):
            m_target = today
        elif today.day in (1, 2) and now.hour >= 9:
            m_target = today.replace(day=1) - timedelta(days=1)
        if m_target is not None:
            m_key = f"{m_target.year}-{m_target.month:02d}"
            st = load_state()
            sent_m = list(st.get("monthly_reports_sent") or [])
            if m_key not in sent_m:
                try:
                    from bricks.token_optimizer import all_gemini_models_paused, claim_auto_task_slot, clear_auto_task_cooldown
                    if all_gemini_models_paused(self.cfg):
                        return False
                except Exception:
                    claim_auto_task_slot = None
                    clear_auto_task_cooldown = None
                try:
                    with SingleInstanceLock(LOCK_FILE):
                        _m_slot = f'monthly_{m_key}'
                        if callable(claim_auto_task_slot) and not claim_auto_task_slot(_m_slot, cooldown_sec=1800):
                            return False
                        vindex, prompts = self._build_index_and_prompts()
                        out_p = self.dispatch('review_engine', run_periodic_review, self.cfg, vindex, 'month', m_target, prompts)
                        if out_p and Path(out_p).exists():
                            if self.cfg.allowed_chat_id:
                                bot.send_message(self.cfg.allowed_chat_id, f'📊 Сформирован анализ месяца: {out_p.stem}')
                            st2 = load_state()
                            sm2 = list(st2.get('monthly_reports_sent') or [])
                            if m_key not in sm2:
                                sm2.append(m_key)
                            st2['monthly_reports_sent'] = sm2[-36:]
                            save_state(st2)
                            if callable(clear_auto_task_cooldown):
                                try:
                                    clear_auto_task_cooldown(_m_slot)
                                except Exception:
                                    pass
                            return True
                        log.warning('Месячный отчет за %s не создан - повтор через 30 мин после снятия пауз.', m_key)
                        return False
                except RuntimeError:
                    return False
        return False

    def maybe_send_sunday_weekly_report(self, bot: TelegramBotClient) -> bool:
        now = datetime.now().astimezone()
        if is_quiet_hours(now):
            return False
        ref_sun: date | None = None
        if now.weekday() == 6 and (now.hour > 20 or (now.hour == 20 and now.minute >= 30)):
            ref_sun = now.date()
        elif now.weekday() in (0, 1) and now.hour >= 9:
            # Автодогон пропущенного воскресного отчета в пн/вт, если в воскресенье ПК был выключен
            ref_sun = now.date() - timedelta(days=now.weekday() + 1)
        if ref_sun is None:
            return False
        iso_y, iso_w, _ = ref_sun.isocalendar()
        wk_key = f"{iso_y}-W{iso_w:02d}"
        st = load_state()
        sent_wks = list(st.get("sunday_reports_sent") or [])
        if wk_key in sent_wks:
            return False
        try:
            from bricks.token_optimizer import all_gemini_models_paused, claim_auto_task_slot, clear_auto_task_cooldown
            if all_gemini_models_paused(self.cfg):
                return False
        except Exception:
            claim_auto_task_slot = None
            clear_auto_task_cooldown = None
        try:
            with SingleInstanceLock(LOCK_FILE):
                _w_slot = f'sunday_{wk_key}'
                if callable(claim_auto_task_slot) and not claim_auto_task_slot(_w_slot, cooldown_sec=1800):
                    return False
                sun_res = self.run_sunday_weekly_report(ref_date=ref_sun, bot=bot, send_tg=True, suppress_fail_tg=True) or {}
                rev_p = str(sun_res.get('review_path') or '').strip()
                if rev_p and Path(rev_p).exists():
                    st2 = load_state()
                    sw2 = list(st2.get('sunday_reports_sent') or [])
                    if wk_key not in sw2:
                        sw2.append(wk_key)
                    st2['sunday_reports_sent'] = sw2[-60:]
                    save_state(st2)
                    if callable(clear_auto_task_cooldown):
                        try:
                            clear_auto_task_cooldown(_w_slot)
                        except Exception:
                            pass
                    log.info('Отправлен воскресный вечерний отчет (цели + финансы) за %s.', wk_key)
                    return True
                log.warning('Воскресный отчет за %s не создан - оставлен в очереди автодогона (cooldown 30 мин, без спама в TG).', wk_key)
                return False
        except RuntimeError:
            return False

    def run_hygiene(self, apply: bool = False, merge_collisions: bool = False) -> dict | None:
        return self.dispatch("vault_hygiene", run_vault_hygiene, self.cfg, apply=apply, merge_collisions=merge_collisions)

    def run_sync_cycle(self, bot: TelegramBotClient) -> bool:
        if self.cfg.allowed_chat_id is None:
            raise RuntimeError("Сначала выполните --setup.")
        self.cfg.daily_dir.mkdir(parents=True, exist_ok=True)
        state = load_state()

        try:
            pulled = self.dispatch("tg_ingest", pull_to_spool, bot, self.cfg, state)
            if pulled:
                log.info("Скачано в буфер (%s): %d сообщ.", self.cfg.ingest_mode, pulled)
        except Exception:
            return True

        self._process_pending_commands(bot, state)

        if not state["pending"]:
            log.info("Новых рефлексий для обработки нет.")
            self.run_daily_changes(force=False)
            return False

        vindex, prompts = self._build_index_and_prompts()
        linker = self._make_linker(vindex, prompts)
        base_domain_routes = parse_domain_routes(prompts.domain_routes) if self.cfg.enable_domain_router else []
        # Мгновенный перехват чистых текстовых справочных запросов (адрес, телефон, досье)
        handled_query_uids: set[int] = set()
        for it in list(state["pending"]):
            has_media = bool(it.get("media_file") or it.get("audio_file") or it.get("media_kind"))
            q_txt = (it.get("text") or "").strip()
            if not has_media and is_text_lookup_query(q_txt):
                ans = self.dispatch("vault_query", answer_vault_query, self.cfg, vindex, q_txt) or "🤷🏼‍♀️Информации нет."
                bot.send_message(self.cfg.allowed_chat_id, ans)
                handled_query_uids.add(it["update_id"])
        if handled_query_uids:
            state["pending"] = [p for p in state["pending"] if p["update_id"] not in handled_query_uids]
            save_state(state)
            if not state["pending"]:
                return False

        grouped: dict[date, list[dict]] = defaultdict(list)
        for it in state["pending"]:
            grouped[date.fromisoformat(it["logical_day"])].append(it)

        gemini = create_gemini_client(self.cfg)
        had_errors = False

        for day, items in sorted(grouped.items()):
            day_name = day.strftime(self.cfg.date_format)
            items.sort(key=lambda x: x["update_id"])
            log.info("Обработка %s (%d сообщ.)...", day_name, len(items))

            prepared, total_bytes, cleanup_paths, hints = [], 0, [], []
            media_labels: list[str] = []
            unsupported_docs: list[str] = []
            for it in items:
                t_str = it["time_str"]
                fwd = f" (исходно от {it['forwarded_date']})" if it.get("forwarded_date") else ""
                mf = it.get("media_file") or it.get("audio_file")
                mk = it.get("media_kind") or ("audio" if it.get("audio_file") else None)
                mm = it.get("media_mime") or it.get("audio_mime") or "audio/ogg"
                if mk == "unsupported_doc":
                    unsupported_docs.append(it.get("media_name") or "файл")
                elif mf:
                    mp = resolve_pending_media_path(mf)
                    if mp.exists():
                        cleanup_paths.append(mp)
                        if mk == "image":
                            b = mp.read_bytes()
                            total_bytes += len(b)
                            orig_img_name = it.get("media_name") or mp.name
                            p_dt_s = it.get("photo_date") or ""
                            p_tm_s = it.get("photo_time") or ""
                            p_src_s = it.get("photo_date_source") or ""
                            if not p_dt_s:
                                e_dt, e_tm, e_src = extract_photo_capture_dt(orig_img_name, b, None)
                                if e_dt is not None:
                                    p_dt_s, p_tm_s, p_src_s = e_dt.strftime(self.cfg.date_format), e_tm, e_src
                            photo_meta_lbl = f"{t_str}{fwd} | файл: {orig_img_name}" + (f" | дата снимка ({p_src_s}): {p_dt_s} {p_tm_s}".rstrip() if p_dt_s else "")
                            hints.append(f"машин бенз пробег спидометр заправка {orig_img_name}")
                            media_labels.append(f"фото: {orig_img_name}")
                            prepared.append(("image", photo_meta_lbl, b, mm, mp.suffix or ".jpg"))
                        elif mk == "document":
                            b = mp.read_bytes()
                            total_bytes += len(b)
                            orig_name = it.get("media_name") or mp.name
                            media_labels.append(f"PDF: {orig_name}")
                            prepared.append(("document", f"{t_str}{fwd} | {orig_name}", b, "application/pdf", ".pdf"))
                        elif mk == "text_doc":
                            orig_name = it.get("media_name") or mp.name
                            txt_body = redact_passwords_only(mp.read_text(encoding="utf-8-sig", errors="replace")[:18000])
                            hints.append(txt_body[:2000])
                            media_labels.append(f"файл: {orig_name}")
                            prepared.append(("text", f"{t_str}{fwd} | Файл {orig_name}", txt_body, "", ""))
                        else:
                            b, mime, ext = preprocess_audio(mp, mm)
                            total_bytes += len(b)
                            media_labels.append("аудио")
                            prepared.append(("audio", f"{t_str}{fwd}", b, mime, ext))
                if it.get("text"):
                    st = redact_passwords_only(it["text"])
                    hints.append(st)
                    prepared.append(("text", f"{t_str}{fwd}", st, "", ""))

            attached_pdfs = {it.get("media_name", "").lower() for it in items if it.get("media_name")}
            for pdf_p in self._find_referenced_pdfs("\n".join(hints), exclude_names=attached_pdfs):
                pb = pdf_p.read_bytes()
                total_bytes += len(pb)
                prepared.append(("document", f"Vault PDF | {pdf_p.name}", pb, "application/pdf", ".pdf"))
                log.info("Автоподключен упомянутый PDF из Vault: %s (%d байт)", pdf_p.name, len(pb))

            if not prepared:
                if unsupported_docs:
                    note_path_u = self.cfg.daily_dir / f"{day_name}.md"
                    q_now = is_quiet_hours()
                    hhmm = datetime.now().astimezone().strftime("%H:%M")
                    u_msg = f"неподдерживаемый формат ({ ', '.join(unsupported_docs) }) - поддерживаются голос, фото, PDF, TXT, MD, CSV, JSON"
                    self.dispatch("daily_writer", append_obsidian_notification, self.cfg, note_path_u, day, hhmm, u_msg, None, q_now)
                    if q_now:
                        self._enqueue_deferred_tg(state, f"⚠️ {u_msg}")
                    else:
                        bot.send_message(self.cfg.allowed_chat_id, f"⚠️ {u_msg}")
                uids = {it["update_id"] for it in items}
                state["pending"] = [p for p in state["pending"] if p["update_id"] not in uids]
                save_state(state)
                continue

            note_path = self.cfg.daily_dir / f"{day_name}.md"
            raw_existing = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
            existing = redact_passwords_only(strip_code_blocks(split_frontmatter(raw_existing)[1])) if raw_existing else ""

            open_candidates = (
                collect_open_candidates(self.cfg, vindex, day, note_path, raw_existing)
                if self.cfg.enable_auto_complete
                else []
            )
            self.dispatch('task_lifecycle', ingest_manual_day_control_paused, self.cfg, vindex, day, raw_existing)
            c_items, p_items = load_control_and_paused(self.cfg, vindex)
            hint_for_routes = "\n".join(hints) + "\n" + existing[-2500:]
            prompt_domain_routes, all_domain_routes = (
                select_routes_for_context(self.cfg, vindex, base_domain_routes, hint_text=hint_for_routes, max_routes=55)
                if self.cfg.enable_domain_router
                else ([], [])
            )
            extra_blocks = [
                format_open_candidates_for_prompt(open_candidates),
                format_lifecycle_for_prompt(c_items, p_items),
                format_domain_routes_for_prompt(self.cfg, vindex, prompt_domain_routes),
            ]

            log.info("[PLATFORM] Промпты синхронизированы из Obsidian (sha256=%s)", prompts.content_sha256)
            prompt = build_daily_prompt(
                collect_second_brain_context(self.cfg, vindex, day, hint_text="\n".join(hints) + "\n" + existing[-2000:]),
                prompts,
                extra_context_blocks=extra_blocks,
            )
            contents: list = [f"Дата рефлексии: {day_name}. Сообщения по порядку:"]
            _prio_llm_ctx = _extract_priority_blocks_for_llm_v81(self.cfg, vindex, day)
            if _prio_llm_ctx:
                contents.append(_prio_llm_ctx)
            if existing:
                contents.append(f"Хвост заметки за этот день (не дублируй):\n---\n{existing[-2500:]}\n---")

            use_files = total_bytes > INLINE_PAYLOAD_LIMIT_BYTES
            uploaded = []
            try:
                with tempfile.TemporaryDirectory() as td:
                    for i, (kind, lbl, payload, mime, ext) in enumerate(prepared):
                        if kind == "text":
                            contents.append(f"[{lbl}] Текст: {payload}")
                        else:
                            if kind == "document":
                                contents.append(f"[{lbl}] Документ PDF (изучи содержание и выдели конкретные действия):")
                            else:
                                contents.append(f"[{lbl}] {'Голосовое' if kind == 'audio' else 'Фото'}:")
                            if use_files:
                                tf = Path(td) / f"m_{i}{ext}"
                                tf.write_bytes(payload)
                                uf = wait_for_file_active(gemini, gemini.files.upload(file=str(tf), config=types.UploadFileConfig(mime_type=mime)))
                                uploaded.append(uf)
                                part = uf
                            else:
                                part = types.Part.from_bytes(data=payload, mime_type=mime)
                            contents.append(part)
                            if kind == "audio" and self.cfg.stt_prepass_model:
                                draft = optional_stt_prepass(gemini, self.cfg.stt_prepass_model, part, prompts.audio_transcription_prompt)
                                if draft:
                                    contents.append(f"Черновая расшифровка: {redact_passwords_only(draft)}")
                    structured = self.dispatch("audio_ai", call_gemini_structured, gemini, self.cfg, prompt, contents, ReflectionOutput)
            except Exception as exc:
                had_errors = True
                log.error("День %s отложен (файлы сохранены на SSD): %s", day_name, exc)
                # CONCIERGE_ALERT_DEDUP_V1: дедупликация повторных алертов в Telegram и Obsidian (1 раз за паузу квот / 1 раз в 3 ч при волне 503)
                _emit_alert = True
                try:
                    from bricks.token_optimizer import should_emit_error_alert
                    _emit_alert = should_emit_error_alert(day_name, str(exc))
                except Exception as _ad_exc:
                    log.warning("[ALERT_DEDUP] Ошибка проверки дедупликации: %s", _ad_exc)
                    _emit_alert = True
                if _emit_alert:
                    hhmm_e = datetime.now().astimezone().strftime("%H:%M")
                    self.dispatch(
                        "daily_writer",
                        append_obsidian_notification,
                        self.cfg,
                        note_path,
                        day,
                        hhmm_e,
                        f"сбой обработки (файлы в буфере SSD, повтор автоматически): {sanitize_secret(str(exc), self.cfg.bot_token)[:180]}",
                        None,
                        is_quiet_hours(),
                    )
                    bot.send_error_alert(self.cfg.allowed_chat_id, state, "gemini_err", f"⚠️ Записи за {day_name} сохранены на ПК, но Gemini не ответил: {str(exc)[:220]}")
                else:
                    log.info("[ALERT_DEDUP] Повторное уведомление за %s подавлено (статус ошибки не изменился).", day_name)
                if isinstance(exc, FatalGeminiError):
                    break
                continue
            finally:
                for uf in uploaded:
                    try:
                        gemini.files.delete(name=uf.name)
                    except Exception:
                        pass

            if getattr(structured, "lookup_query", ""):
                q_ans = self.dispatch("vault_query", answer_vault_query, self.cfg, vindex, structured.lookup_query) or "🤷🏼‍♀️Информации нет."
                bot.send_message(self.cfg.allowed_chat_id, q_ans)
                if getattr(structured, "is_pure_query", False):
                    uids = {it["update_id"] for it in items}
                    state["pending"] = [p for p in state["pending"] if p["update_id"] not in uids]
                    save_state(state)
                    for fp in cleanup_paths:
                        try:
                            fp.unlink()
                        except OSError:
                            pass
                    continue
            try:
                from bricks.token_optimizer import clear_day_error_alerts
                clear_day_error_alerts(day_name)
            except Exception:
                pass
            norm_data = normalize_reflection_output(structured, vindex, prompts.proper_nouns, self.cfg.date_format, linker=linker)

            # 1. Автоотметка [x] выполненных задач дня/недели и Квадрата Харады (ДО пересчета остатка дня!)
            comp_res = self.dispatch(
                "completion_sync", apply_completions, self.cfg, day, open_candidates, structured.completed_items
            ) or {"done_tasks": [], "done_harada": [], "needs_confirm": []}

            # 2. Запись фактов в профильные заметки Vault (Отжимание, пол, зал, Коммунальные платежи, Савчука)
            domain_updates = self.dispatch(
                "domain_router",
                apply_domain_entries,
                self.cfg,
                vindex,
                day,
                all_domain_routes,
                structured.domain_entries,
                linker=linker,
                proper_nouns=prompts.proper_nouns,
            ) or []

            # 3. Сквозной роутинг новых задач в планы дня/недели/месяца/года
            route_res = self.dispatch("plan_router", route_tasks_to_plans, self.cfg, vindex, day, norm_data)
            routed_cnt, routed_keys = route_res if isinstance(route_res, tuple) else (0, set())

            # 3b. Жизненный цикл задач ([/] ход/причина, 🟥 К контроль, ⏸️ отложенные)
            _has_audio_in_batch = any(str(it.get("media_kind") or "") == "audio" for it in items)
            _op_literal_txt = "" if _has_audio_in_batch else "\n".join(str(it.get("text") or "") for it in items if it.get("text"))
            lc_summary = self.dispatch(
                "task_lifecycle",
                apply_lifecycle_updates,
                self.cfg,
                vindex,
                day,
                open_candidates,
                structured.lifecycle_updates,
                linker=linker,
                proper_nouns=prompts.proper_nouns,
                operator_text=_op_literal_txt,
            ) or []
            c_after, p_after = load_control_and_paused(self.cfg, vindex)
            c_day_lines, p_day_lines = format_control_and_paused_for_day(c_after, p_after)

            # 4. Запись дневной рефлексии (с блоками Контроль и Отложенные строго над Невыполненными)
            uncompleted_cnt = self.dispatch(
                "daily_writer", write_daily_reflection, self.cfg, vindex, note_path, day, norm_data, routed_keys, False, c_day_lines, p_day_lines
            ) or 0
            if getattr(structured, "needs_deep_answer", False):
                da_topic = (getattr(structured, "deep_answer_topic", "") or "").strip() or "\n".join(hints)[:500]
                da_media = [c for c in contents[1:] if not isinstance(c, str) or c.startswith("[")]
                da_res = self.dispatch("deep_answer", exec_deep_answer, self.cfg, vindex, prompts, da_topic, da_media, "\n".join(hints), True, day)
                if da_res and da_res.get("obsidian_markdown"):
                    self.dispatch("daily_writer", write_deep_answer_section, self.cfg, note_path, day, str(da_res["obsidian_markdown"]))
                    if is_quiet_hours():
                        self._enqueue_deferred_tg(state, str(da_res.get("telegram_markdown") or ""))
                    elif da_res.get("telegram_markdown"):
                        bot.send_message(self.cfg.allowed_chat_id, str(da_res["telegram_markdown"])[:3900])

            uids = {it["update_id"] for it in items}
            state["pending"] = [p for p in state["pending"] if p["update_id"] not in uids]
            save_state(state)
            for fp in cleanup_paths:
                try:
                    fp.unlink()
                except OSError:
                    pass

            dei = calc_harada_dei(self.cfg, day)
            t_cnt = sum(len(ts) for _, _, _, ts in norm_data["task_groups"])
            log.info(
                "Сохранено: %s (закрыто [x]: %d+%d Харада, профильных: %d, задач: %d, в планы: %d, остаток: %d)",
                note_path, len(comp_res.get("done_tasks", [])), len(comp_res.get("done_harada", [])),
                len(domain_updates), t_cnt, routed_cnt, uncompleted_cnt,
            )
            # Слой 2 унифицированного распределения: детерминированная сверка Итоги и мысли -> ВСЕ хранилища Vault (0 запросов Gemini)
            try:
                from bricks.unified_storage import sync_diary_themes_to_storages
                _post_note_txt = note_path.read_text(encoding="utf-8-sig", errors="ignore") if note_path.exists() else ""
                _extra_dom = sync_diary_themes_to_storages(self.cfg, vindex, day, _post_note_txt, linker=linker, proper_nouns=prompts.proper_nouns, dry_run=False)
                if _extra_dom:
                    domain_updates = list(domain_updates) + _extra_dom
            except Exception as _us_exc:
                log.warning("[UNIFIED_SYNC] Ошибка сверки хранилищ: %s", _us_exc)
            report_text = format_sync_telegram_report(
                day_name, len(items), norm_data, comp_res, domain_updates, routed_cnt, uncompleted_cnt, dei, lifecycle_updates=lc_summary
            )
            quiet_now = is_quiet_hours()
            hhmm_ok = datetime.now().astimezone().strftime("%H:%M")
            src_lbl = ", ".join(dict.fromkeys(media_labels)) if media_labels else "текст"
            obs_header = (
                f"обработано {len(items)} сообщ. ({src_lbl}) - задач: {t_cnt}, в планы: {routed_cnt}, "
                f"профильных: {len(domain_updates)}, закрыто [x]: {len(comp_res.get('done_tasks', [])) + len(comp_res.get('done_harada', []))}"
            )
            obs_details: list[str] = []
            if report_text:
                for rln in report_text.splitlines():
                    rs = rln.strip()
                    if rs.startswith(("–", "-")):
                        obs_details.append(rs.lstrip("–- ").strip())
            if unsupported_docs:
                obs_details.append(f"пропущены неподдерживаемые файлы: {', '.join(unsupported_docs)}")
            self.dispatch(
                "daily_writer",
                append_obsidian_notification,
                self.cfg,
                note_path,
                day,
                hhmm_ok,
                obs_header,
                obs_details,
                quiet_now,
            )
            # CONCIERGE_SILENT_QUIET_REPLY_V1: в тихие часы (22:00-05:50) отвечаем сразу, но без звука
            if report_text:
                bot.send_message(self.cfg.allowed_chat_id, report_text, disable_notification=bool(quiet_now))
            elif quiet_now:
                bot.send_message(self.cfg.allowed_chat_id, f"📝 {day_name}: {obs_header}", disable_notification=True)

        self.run_daily_changes(force=True)
        try:
            from bricks.task_ssot_sync import sync_tasks_ssot
            self.dispatch("task_ssot_sync", sync_tasks_ssot, self.cfg, vindex, date.today(), True)
        except Exception as _ssot_exc:
            log.warning("[TASK_SSOT] Ошибка синхронизации SQLite: %s", _ssot_exc)
        if self.cfg.enable_reminders:
            self.dispatch("reminder_engine", export_and_sync_schedule, self.cfg, vindex)
        if not is_quiet_hours():
            self.flush_deferred_tg_notifications(bot)
        return had_errors

# SEC_URLLIB3_TOKEN_MASK_V79
import logging as _log_sec79

class _BotTokenMaskFilter79(_log_sec79.Filter):
    _RX = re.compile(r"bot\d{7,12}:[A-Za-z0-9_\-]{20,}")
    def filter(self, record: _log_sec79.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if self._RX.search(msg):
                record.msg = self._RX.sub("bot***", msg)
                record.args = ()
        except Exception:
            pass
        return True

def _install_bot_token_mask_v79() -> None:
    flt = _BotTokenMaskFilter79()
    for lg_name in ("", "urllib3", "urllib3.connectionpool", "requests"):
        lg = _log_sec79.getLogger(lg_name)
        if not any(isinstance(f, _BotTokenMaskFilter79) for f in lg.filters):
            lg.addFilter(flt)
        for h in lg.handlers:
            if not any(isinstance(f, _BotTokenMaskFilter79) for f in h.filters):
                h.addFilter(flt)

_install_bot_token_mask_v79()

# V81_PRIORITY_CONTEXT_FOR_LLM
def _extract_priority_blocks_for_llm_v81(cfg: Config, vindex: FullVaultIndex, day: date) -> str:
    from bricks.daily_writer import PRIORITY_HEADING_RE
    from lego_core import find_outside_fences, find_section_end
    chunks: list[str] = []
    for off, lbl in ((0, 'сегодня'), (1, 'завтра')):
        d = day + timedelta(days=off)
        ds = d.strftime(cfg.date_format)
        p = (vindex.dated_notes.get(d) if vindex is not None else None) or (cfg.daily_dir / f'{ds}.md')
        if not p or not Path(p).exists():
            continue
        raw_n = Path(p).read_text(encoding='utf-8-sig', errors='ignore')
        sec = find_outside_fences(raw_n, PRIORITY_HEADING_RE)
        if not sec:
            continue
        _, h_end, m = sec
        s_end = find_section_end(raw_n, h_end, len(m.group('hashes')))
        body = raw_n[h_end:s_end].strip()
        if body:
            chunks.append(f'Уже запланировано на {lbl} ({ds}) - НЕ ДУБЛИРУЙ смыслово:\n{body[:2800]}')
    return '\n\n'.join(chunks)

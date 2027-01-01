import argparse
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.tg_ingest import TelegramBotClient
from lego_core import LOCK_FILE, NO_WINDOW, REMINDERS_LOCK_FILE, SCRIPT_PATH, SingleInstanceLock, load_config, log
from platform_concierge import ConciergePlatform

TASK_NAME = "ObsidianReflectionAutopilot"
REMINDER_TASK_NAME = "ObsidianRemindersTick"
STARTUP_SHORTCUT_NAME = "ObsidianReflectionAutopilot.lnk"


def _register_schtask(task_name: str, description: str, interval: str, exec_limit: str, pyw: Path, args_str: str) -> None:
    start_b = (datetime.now() + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    xml_text = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{xml_escape(description)}</Description></RegistrationInfo>
  <Triggers><TimeTrigger><Repetition><Interval>{interval}</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>{start_b}</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled><Hidden>false</Hidden><ExecutionTimeLimit>{exec_limit}</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{xml_escape(str(pyw))}</Command><Arguments>{xml_escape(args_str)}</Arguments><WorkingDirectory>{xml_escape(str(BASE_DIR))}</WorkingDirectory></Exec></Actions>
</Task>"""
    with tempfile.TemporaryDirectory() as td:
        xf = Path(td) / "task.xml"
        xf.write_text(xml_text, encoding="utf-16")
        res = subprocess.run(
            ["schtasks", "/Create", "/TN", task_name, "/XML", str(xf), "/F"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="oem", errors="ignore", creationflags=NO_WINDOW,
        )
        if res.returncode != 0:
            log.error("Ошибка schtasks (%s, код %d): %s %s", task_name, res.returncode, res.stdout.strip(), res.stderr.strip())
            sys.exit(1)


def install_autopilot() -> None:
    if os.name != "nt":
        sys.exit(1)
    py_dir = Path(sys.executable).resolve().parent
    pyw = (py_dir / "pythonw.exe") if (py_dir / "pythonw.exe").exists() else Path(sys.executable).resolve()
    lnk = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_SHORTCUT_NAME

    env = os.environ.copy()
    env.update({"OBS_LNK": str(lnk), "OBS_TARGET": str(pyw), "OBS_ARGS": f'"{SCRIPT_PATH}" --startup-delay 45', "OBS_WD": str(BASE_DIR)})
    ps = '$w=New-Object -ComObject WScript.Shell;$s=$w.CreateShortcut($env:OBS_LNK);$s.TargetPath=$env:OBS_TARGET;$s.Arguments=$env:OBS_ARGS;$s.WorkingDirectory=$env:OBS_WD;$s.Save()'
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, env=env, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)

    _register_schtask(TASK_NAME, "Obsidian LEGO Concierge Autopilot (v7.0)", "PT15M", "PT10M", pyw, f'"{SCRIPT_PATH}"')
    _register_schtask(REMINDER_TASK_NAME, "Obsidian LEGO Reminders 1-min Tick (v7.0)", "PT1M", "PT10M", pyw, f'"{SCRIPT_PATH}" --tick-reminders')
    log.info("Автопилот v7.0 установлен: %s + %s (15 мин) + %s (1 мин).", lnk.name, TASK_NAME, REMINDER_TASK_NAME)


def uninstall_autopilot() -> None:
    if os.name != "nt":
        return
    lnk = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_SHORTCUT_NAME
    if lnk.exists():
        lnk.unlink()
    for tn in (TASK_NAME, REMINDER_TASK_NAME):
        subprocess.run(["schtasks", "/Delete", "/TN", tn, "/F"], stdin=subprocess.DEVNULL, capture_output=True, creationflags=NO_WINDOW)
    log.info("Автопилот (основной цикл и тик напоминаний) удален.")


def main() -> None:
    p = argparse.ArgumentParser(description="Obsidian LEGO Concierge Launcher (v7.0)")
    p.add_argument("--check", action="store_true", help="Диагностика платформы, безопасности и кубиков")
    p.add_argument("--dry-run", action="store_true", help="Просмотр очереди без траты токенов")
    p.add_argument("--replay-text", type=str, help="Пробный прогон текста без записи")
    p.add_argument("--setup", action="store_true", help="Привязка бота или проверка связи")
    p.add_argument("--selftest", action="store_true", help="Офлайн-проверка платформы и кубиков")
    p.add_argument("--pipeline", action="store_true", help="Запуск единого системного контура (активные месяцы)")
    p.add_argument("--pipeline-full", action="store_true", help="Запуск единого системного контура по всему году")
    p.add_argument("--hygiene", action="store_true", help="Аудит структуры Vault")
    p.add_argument("--relink-vault", action="store_true", help="Автолинковка кликабельных ссылок и дат по всему массиву Obsidian")
    p.add_argument("--offline", action="store_true", help="Офлайн-режим без вызовов Gemini API (для --fssp-audit)")
    p.add_argument("--apply", action="store_true", help="Применить перенос в --hygiene")
    p.add_argument("--merge-collisions", action="store_true", help="Безопасно слить коллизии дат")
    p.add_argument("--people-audit", action="store_true", help="Сбор и обобщение досье по всем персонажам Obsidian")
    p.add_argument("--finance-audit", action="store_true", help="Аудит и обновление Финансового учета (13 категорий, подушка, цели SMART)")
    p.add_argument("--sunday-report", action="store_true", help="Сформировать и отправить воскресный отчет (цели + финансы)")
    p.add_argument("--daily-changes", action="store_true", help="Сформировать ежедневную сводку всех изменений за день в Obsidian")
    p.add_argument("--fssp-audit", action="store_true", help="Сбор и обновление реестра исполнительных производств (ФССП)")
    p.add_argument("--deep-answer", type=str, default="", help="Подготовить исчерпывающий ответ и аналитику (Obsidian + Web) по вопросу")
    p.add_argument("--deep-answer-day", type=str, default="", help="Разобрать вопросы и разъяснения из карточки указанного дня дд.мм.гггг")
    p.add_argument("--files", nargs="*", default=[], help="Дополнительные файлы (фото/PDF/аудио/TXT) для --deep-answer")
    p.add_argument("--no-web", action="store_true", help="Отключить внешний веб-поиск в --deep-answer")
    p.add_argument("--person", type=str, default="", help="Фильтр персонажей через запятую (например Денисов,Останин)")
    p.add_argument("--car-audit", action="store_true", help="Полный анализ истории и таблиц машины из дневников")
    p.add_argument("--since", type=str, help="Начальная дата выборки дд.мм.гггг (для --car-audit)")
    p.add_argument("--reset-cache", action="store_true", help="Сбросить кэш пакетов --car-audit")
    p.add_argument("--review", choices=["week", "month", "year"], help="Каскадный анализ периода")
    p.add_argument("--finalize-day", action="store_true", help="Вечерняя сборка Журнала результатов дня по темам и важности")
    p.add_argument("--tick-reminders", action="store_true", help="1-минутный тик напоминаний и вечерней проверки журнала")
    p.add_argument("--reminders-preview", action="store_true", help="Показать ближайшие запланированные напоминания без отправки")
    p.add_argument("--date", type=str, help="Опорная дата дд.мм.гггг")
    p.add_argument("--cmd", type=str, help="Выполнить команду консьержа (например /status)")
    p.add_argument("--install-autopilot", action="store_true", help="Установить автопилот Windows (15 мин + 1 мин напоминания)")
    p.add_argument("--uninstall-autopilot", action="store_true", help="Удалить автопилот Windows")
    p.add_argument("--startup-delay", type=int, default=0)
    args = p.parse_args()

    if args.startup_delay > 0:
        time.sleep(args.startup_delay)
    if args.install_autopilot:
        install_autopilot()
        return
    if args.uninstall_autopilot:
        uninstall_autopilot()
        return

    cfg = load_config()
    platform = ConciergePlatform(cfg)

    if getattr(args, "pipeline", False) or getattr(args, "pipeline_full", False):
        from bricks.system_pipeline import render_pipeline_advisory_telegram, run_unified_system_pipeline
        _pr = run_unified_system_pipeline(apply=True, full_year_finance=bool(getattr(args, "pipeline_full", False)), run_gate=True)
        print(render_pipeline_advisory_telegram(_pr))
        sys.exit(0 if _pr["ok"] else 1)
    if args.selftest:
        platform.run_selftest()
        return
    if args.reminders_preview:
        print(platform.run_reminders_preview())
        return
    if args.replay_text:
        platform.run_replay_text(args.replay_text)
        return
    if args.car_audit:
        since_dt = datetime.strptime(args.since, cfg.date_format).date() if args.since else None
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_car_audit(apply=args.apply, since=since_dt, reset_cache=args.reset_cache)
            if not res or res.get("had_errors"):
                sys.exit(1)
        return
    if args.finance_audit:
        since_dt = datetime.strptime(args.since, cfg.date_format).date() if getattr(args, 'since', None) else None
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_finance_audit(apply=args.apply, since=since_dt, reset_cache=getattr(args, 'reset_cache', False))
            if not res or res.get("had_errors"):
                sys.exit(1)
        return
    if args.deep_answer or args.deep_answer_day:
        ref_d = datetime.strptime(args.deep_answer_day, cfg.date_format).date() if args.deep_answer_day else date.today()
        extra_t = ''
        if args.deep_answer_day:
            dp = cfg.daily_dir / f'{ref_d.strftime(cfg.date_format)}.md'
            if dp.exists():
                extra_t = dp.read_text(encoding='utf-8-sig', errors='ignore')
        q_str = args.deep_answer or f'Выдели все вопросы и разъяснения за {ref_d.strftime(cfg.date_format)} и дай исчерпывающие ответы с указанием пробелов в базе'
        m_paths = [Path(x) for x in (args.files or [])]
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_deep_answer(query=q_str, media_paths=m_paths, extra_text=extra_t, enable_web=(not args.no_web), write_to_day=(ref_d if args.apply else None))
            if not res:
                sys.exit(1)
            print(res.get('obsidian_markdown', ''))
        return
    if args.fssp_audit:
        since_dt = datetime.strptime(args.since, cfg.date_format).date() if getattr(args, 'since', None) else None
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_fssp_audit(apply=args.apply, since=since_dt, reset_cache=getattr(args, 'reset_cache', False), offline=getattr(args, 'offline', False))
            if not res or res.get("had_errors"):
                sys.exit(1)
        return
    if args.daily_changes:
        ref = datetime.strptime(args.date, cfg.date_format).date() if args.date else None
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_daily_changes(target_day=ref, force=True) or {}
            if res.get("telegram_text"):
                print(res["telegram_text"])
            if args.apply and cfg.allowed_chat_id:
                bot = TelegramBotClient(cfg.bot_token)
                try:
                    bot.send_message(cfg.allowed_chat_id, str(res.get("telegram_text") or "")[:3900])
                finally:
                    bot.close()
        return
    if args.sunday_report:
        ref = datetime.strptime(args.date, cfg.date_format).date() if args.date else date.today()
        with SingleInstanceLock(LOCK_FILE):
            bot = TelegramBotClient(cfg.bot_token)
            try:
                platform.run_sunday_weekly_report(ref_date=ref, bot=bot, send_tg=args.apply)
            finally:
                bot.close()
        return
    if args.people_audit:
        with SingleInstanceLock(LOCK_FILE):
            res = platform.run_people_audit(apply=args.apply, person_filter=args.person, reset_cache=getattr(args, 'reset_cache', False))
            if not res or res.get("had_errors"):
                sys.exit(1)
        return
    if args.relink_vault:
        from bricks.vault_hygiene import run_vault_relink
        with SingleInstanceLock(LOCK_FILE):
            run_vault_relink(cfg, apply=args.apply)
        return
    if args.hygiene:
        platform.run_hygiene(apply=args.apply, merge_collisions=args.merge_collisions)
        return
    if args.review:
        ref = datetime.strptime(args.date, cfg.date_format).date() if args.date else date.today()
        with SingleInstanceLock(LOCK_FILE):
            out = platform.run_review(args.review, ref)
            if out:
                log.info("Готово: %s", out)
        return
    if args.tick_reminders:
        try:
            with SingleInstanceLock(REMINDERS_LOCK_FILE):
                bot = TelegramBotClient(cfg.bot_token)
                try:
                    platform.run_reminders_tick(bot)
                    platform.maybe_auto_finalize_today(bot)
                    platform.maybe_close_previous_day_uncompleted()
                    platform.maybe_send_sunday_weekly_report(bot)
                    platform.maybe_run_monthly_and_yearly_reviews(bot)
                finally:
                    bot.close()
        except RuntimeError as exc:
            log.debug("Тик напоминаний пропущен: %s", exc)
        return

    had_errors = False
    try:
        with SingleInstanceLock(LOCK_FILE):
            bot = TelegramBotClient(cfg.bot_token)
            try:
                if args.check:
                    platform.run_check(bot)
                elif args.dry_run:
                    platform.run_dry_run(bot)
                elif args.setup:
                    platform.run_setup(bot)
                elif args.cmd:
                    platform.handle_telegram_command(bot, args.cmd)
                elif args.finalize_day:
                    ref = datetime.strptime(args.date, cfg.date_format).date() if args.date else date.today()
                    platform.run_finalize_day(ref, bot=bot)
                else:
                    had_errors = platform.run_sync_cycle(bot)
            finally:
                bot.close()
    except RuntimeError as exc:
        log.error("%s", exc)
        sys.exit(1)

    if had_errors:
        sys.exit(1)


if __name__ == "__main__":
    main()

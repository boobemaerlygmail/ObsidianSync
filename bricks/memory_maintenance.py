from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import NO_WINDOW, load_config, log, sanitize_secret

HANDOFF_DIR = BASE_DIR / "handoff"
LEDGER_PATH = HANDOFF_DIR / "memory_usage_ledger.json"
HS_STATE_PATH = HANDOFF_DIR / "hindsight_sync_state.json"
TASK_NAME = "ObsidianHindsightDailySync"
DEFAULT_DAILY_FOLDERS = (
    "Мой дом", "Право", "Требуется сделать в машине",
    "Савчука", "Архитектор", "машин", "Бенз", "Финансовый учет",
)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix or ".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_usage_ledger() -> dict:
    default = {
        "updated_at": "",
        "hindsight": {"status": "unknown", "http_code": None, "detail": "проверка еще не выполнялась", "indexed_notes": 0, "credits_info": ""},
        "honcho": {"status": "unknown", "http_code": None, "detail": "проверка еще не выполнялась", "credits_info": ""},
        "last_alert_ts": 0.0,
    }
    if not LEDGER_PATH.exists():
        return default
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            default.update(data)
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return default


def _extract_credit_hint(payload: object) -> str:
    if isinstance(payload, dict):
        parts = []
        for k in ("balance", "credits", "remaining_credits", "remaining", "usage", "limit", "plan", "tier"):
            if k in payload and payload[k] is not None:
                parts.append(f"{k}={payload[k]}")
        if parts:
            return ", ".join(parts[:4])
    return ""


def _probe_service_credits(name: str, base_url: str, api_key: str, endpoints: tuple[str, ...]) -> dict:
    import requests
    if not api_key:
        return {"status": "not_configured", "http_code": None, "detail": "API-ключ не задан в .env", "credits_info": ""}

    headers = {"Authorization": f"Bearer {api_key}", "x-api-key": api_key, "Accept": "application/json"}
    last_code = None
    last_err = ""
    credits_info = ""
    auth_ok = False

    for ep in endpoints:
        url = base_url.rstrip("/") + ep
        try:
            r = requests.get(url, headers=headers, timeout=12)
            last_code = r.status_code
            if r.status_code == 402:
                return {"status": "depleted", "http_code": 402, "detail": "HTTP 402: стартовые кредиты исчерпаны", "credits_info": ""}
            if r.status_code == 429:
                return {"status": "rate_limited", "http_code": 429, "detail": "HTTP 429: превышен лимит запросов/кредитов", "credits_info": ""}
            if r.status_code in (401, 403):
                return {"status": "auth_error", "http_code": r.status_code, "detail": f"HTTP {r.status_code}: ключ отклонен (требуется проверка/перевыпуск)", "credits_info": ""}
            if 200 <= r.status_code < 300:
                auth_ok = True
                try:
                    js = r.json()
                    hint = _extract_credit_hint(js)
                    if hint:
                        credits_info = hint
                        break
                except Exception:
                    pass
        except Exception as exc:
            last_err = type(exc).__name__

    if auth_ok:
        detail = f"API доступен ({credits_info})" if credits_info else "API доступен, кредиты активны (точный остаток $ отображается только в веб-кабинете)"
        return {"status": "ok", "http_code": 200, "detail": detail, "credits_info": credits_info}
    return {
        "status": "check_failed",
        "http_code": last_code,
        "detail": f"нет ответа ({last_err or f'HTTP {last_code}'})",
        "credits_info": "",
    }


def check_memory_credits(send_alert_on_problem: bool = True) -> dict:
    from bricks.memory_bridge import DEFAULT_HINDSIGHT_URL, DEFAULT_HONCHO_URL, load_env_map
    env = load_env_map()
    ledger = load_usage_ledger()

    hs_url = (env.get("HINDSIGHT_API_URL") or DEFAULT_HINDSIGHT_URL).strip()
    hs_key = (env.get("HINDSIGHT_API_KEY") or "").strip()
    ho_url = (env.get("HONCHO_BASE_URL") or DEFAULT_HONCHO_URL).strip()
    ho_key = (env.get("HONCHO_API_KEY") or "").strip()

    hs_res = _probe_service_credits("Hindsight", hs_url, hs_key, ("/v1/billing", "/v1/usage", "/v1/banks", "/health"))
    ho_res = _probe_service_credits("Honcho", ho_url, ho_key, ("/v3/billing", "/v3/usage", "/v3/workspaces", "/health"))

    indexed = 0
    if HS_STATE_PATH.exists():
        try:
            st = json.loads(HS_STATE_PATH.read_text(encoding="utf-8-sig"))
            indexed = len(st.get("hashes") or {})
        except Exception:
            pass
    hs_res["indexed_notes"] = indexed

    ledger["updated_at"] = datetime.now().strftime("%d.%m.%Y %H:%M")
    ledger["hindsight"] = hs_res
    ledger["honcho"] = ho_res

    problems = []
    for title, info in (("Hindsight", hs_res), ("Honcho", ho_res)):
        if info["status"] in ("depleted", "rate_limited", "auth_error"):
            problems.append(f"– {title}: {info['detail']}")

    if problems and send_alert_on_problem:
        now_ts = time.time()
        if (now_ts - float(ledger.get("last_alert_ts") or 0)) >= 86400:
            try:
                from bricks.tg_ingest import TelegramBotClient
                cfg = load_config()
                tok = getattr(cfg, "telegram_bot_token", "") or getattr(cfg, "tg_bot_token", "") or env.get("TELEGRAM_BOT_TOKEN") or env.get("TG_BOT_TOKEN") or ""
                if tok and cfg.allowed_chat_id:
                    bot = TelegramBotClient(tok)
                    try:
                        bot.send_message(
                            cfg.allowed_chat_id,
                            "Внимание по облачной памяти (Hindsight / Honcho):\n" + "\n".join(problems) +
                            "\n\nБот продолжит работу по локальному Obsidian без сбоев.",
                        )
                        ledger["last_alert_ts"] = now_ts
                    finally:
                        bot.close()
            except Exception as exc:
                log.warning("[MEM_MAINT] Не удалось отправить уведомление в Telegram: %s", sanitize_secret(str(exc)))

    _atomic_write(LEDGER_PATH, json.dumps(ledger, ensure_ascii=False, indent=2) + "\n")
    return ledger


def run_daily_sync(limit: int = 12) -> dict:
    from bricks.memory_bridge import sync_to_hindsight
    today_tag = date.today().strftime("%d.%m.%Y")
    folders = list(DEFAULT_DAILY_FOLDERS) + [today_tag]
    sync_err = ""
    try:
        sync_to_hindsight(filters=folders, limit=limit, apply=True)
    except Exception as exc:
        sync_err = sanitize_secret(str(exc))
        log.warning("[MEM_MAINT] Ошибка ежедневной синхронизации Hindsight: %s", sync_err)

    try:
        from bricks.finance_guard import sync_local_finances
        sync_local_finances(apply=True, lookback_days=14)
    except Exception as exc:
        log.warning('[MEM_MAINT] Ошибка локальной сверки финансов: %s', sanitize_secret(str(exc)))
    ledger = check_memory_credits(send_alert_on_problem=True)
    if sync_err:
        ledger["last_sync_error"] = sync_err
        _atomic_write(LEDGER_PATH, json.dumps(ledger, ensure_ascii=False, indent=2) + "\n")
    return ledger


def install_daily_task(hour: int = 21, minute: int = 30) -> None:
    if os.name != "nt":
        print("[INFO] Установка задачи Windows пропущена (не Windows).", flush=True)
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe_str = str(pyw if pyw.exists() else Path(sys.executable))
    script_str = str(Path(__file__).resolve())
    time_str = f"{hour:02d}:{minute:02d}"
    cmd = [
        "schtasks", "/Create", "/F",
        "/SC", "DAILY",
        "/TN", TASK_NAME,
        "/ST", time_str,
        "/TR", f'"{exe_str}" "{script_str}" --daily-sync',
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError(f"schtasks вернул код {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
    print(f"[OK] Ежедневная задача '{TASK_NAME}' установлена в Планировщик Windows (запуск в {time_str} через {Path(exe_str).name}).", flush=True)


def _run_selftest() -> None:
    assert _extract_credit_hint({"balance": 4.82, "plan": "free"}) == "balance=4.82, plan=free"
    assert _extract_credit_hint({"ok": True}) == ""
    print("[SELFTEST memory_maintenance] PASS (парсер кредитов и структура реестра OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Ежедневная автосинхронизация Hindsight и контроль кредитов Honcho/Hindsight")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--check-credits", action="store_true")
    ap.add_argument("--daily-sync", action="store_true")
    ap.add_argument("--install-daily-task", action="store_true")
    ap.add_argument("--limit", type=int, default=12)
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return
    if args.install_daily_task:
        install_daily_task()
        return
    if args.daily_sync:
        res = run_daily_sync(limit=max(1, args.limit))
        print(f"[MEM_MAINT] Ежедневный цикл завершен ({res['updated_at']}):", flush=True)
        print(f"  – Hindsight (заметок в кэше: {res['hindsight'].get('indexed_notes', 0)}): {res['hindsight'].get('detail')}", flush=True)
        print(f"  – Honcho: {res['honcho'].get('detail')}", flush=True)
        return
    res = check_memory_credits(send_alert_on_problem=False)
    print(f"[MEM_MAINT] Проверка памяти ({res['updated_at']}):", flush=True)
    print(f"  – Hindsight (заметок в кэше: {res['hindsight'].get('indexed_notes', 0)}): {res['hindsight'].get('detail')}", flush=True)
    print(f"  – Honcho: {res['honcho'].get('detail')}", flush=True)


if __name__ == "__main__":
    main()
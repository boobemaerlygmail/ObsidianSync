import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from bricks.vault_query import extract_photo_capture_dt
from lego_core import (
    ERROR_ALERT_COOLDOWN_SEC,
    LEGACY_AUDIO_DIR,
    PENDING_MEDIA_DIR,
    Config,
    is_quiet_hours,
    log,
    sanitize_secret,
    save_state,
)

MAX_FORWARD_RESCUE_DAYS = 7
MAX_MEDIA_BYTES = 20 * 1024 * 1024
ALLOWED_MEDIA_EXTS = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav", ".mp4", ".jpg", ".jpeg", ".png", ".webp", ".pdf", ".txt", ".md", ".csv", ".json"}
CONCIERGE_CMDS = ("/status", "/prompts", "/security", "/reminders", "/control", "/close_day", "/week", "/month", "/year", "/hygiene", "/car_audit", "/people_audit", "/find", "/info", "/who", "/finance", "/sunday_report", "/daily_changes", "/changes", "/fssp_audit", "/answer", "/analyze", "/help", "/car", "/fssp", "/sav", "/quota", "/mem", "/sync_mem", "/help_ext", "/fuel", "/fin", "/legal", "/house", "/car_cost", "/kaizen", "/kpi", "/director", "/brief", "/штаб", "/reply", "/ответ", "/dialog", "/road", "/дорога", "/house_mode", "/дом_режим", "/close_goal", "/audit_v4", "/architect", "/audit_b", "/контур_б", "/аудит_б", "/debt", "/biz", "/бизнес", "/menu", "/меню", "/start", "/obs_view")


def _capture_concierge_cmd(msg: dict, state: dict) -> bool:
    # TG_NAV_CAPTURE_V2: перехват кнопок 8-сферного меню, режима ожидания и авто-триггеров ДО проверки '/'
    txt = (msg.get("text") or "").strip()
    if not txt:
        return False
    if not txt.startswith("/"):
        try:
            from bricks.tg_nav_menu import translate_incoming_text_to_command
            _nav_mapped = translate_incoming_text_to_command(txt)
            if _nav_mapped:
                txt = _nav_mapped
                msg["text"] = _nav_mapped
        except Exception as _nav_exc:
            log.warning("[NAV_MENU] Ошибка перехвата кнопки в _capture_concierge_cmd: %s", _nav_exc)
    if not txt.startswith("/"):
        return False
    cmd_head = txt.split(maxsplit=1)[0].split("@")[0].lower()
    if cmd_head in CONCIERGE_CMDS:
        state.setdefault("commands", []).append(txt)
        return True
    return False

def is_authorized_message(msg: dict | None, cfg: Config) -> tuple[bool, str]:
    if not isinstance(msg, dict):
        return False, "empty_message"
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return False, f"non_private_chat:{chat.get('type')}"
    if cfg.allowed_chat_id is None:
        return False, "allowed_chat_id_unset"
    try:
        chat_id = int(chat["id"])
    except (KeyError, TypeError, ValueError):
        return False, "invalid_chat_id"
    if chat_id != cfg.allowed_chat_id:
        return False, "chat_id_mismatch"
    sender = msg.get("from") or {}
    if sender.get("is_bot"):
        return False, "sender_is_bot"
    expected_uid = cfg.allowed_user_id if cfg.allowed_user_id is not None else cfg.allowed_chat_id
    if sender.get("id") is not None:
        try:
            if int(sender["id"]) != expected_uid:
                return False, "user_id_mismatch"
        except (TypeError, ValueError):
            return False, "invalid_user_id"
    return True, "ok"


def _record_security_block(bot: "TelegramBotClient", cfg: Config, state: dict, uid: int, reason: str) -> None:
    log.warning("[SECURITY] Заблокировано неавторизованное сообщение update=%d (причина: %s)", uid, reason)
    state["security_blocked"] = int(state.get("security_blocked", 0)) + 1
    bot.send_error_alert(
        cfg.allowed_chat_id,
        state,
        "sec_unauth",
        "🛡️ [Безопасность] Заблокирована попытка обращения к боту из постороннего чата или аккаунта. Подробности в C:\\ObsidianSync\\sync.log.",
    )


def _make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3, connect=3, read=3, backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


class TelegramBotClient:
    def __init__(self, token: str):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{token}"
        self.session = _make_session()

    def close(self) -> None:
        self.session.close()

    def request(self, method: str, params: dict | None = None, timeout: int = 30) -> dict:
        try:
            resp = self.session.post(f"{self.base_url}/{method}", json=params or {}, timeout=timeout)
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(f"Сбой сети Telegram ({method}): {sanitize_secret(str(exc), self.token)}") from None
        if not data.get("ok"):
            code = data.get("error_code")
            desc = sanitize_secret(str(data.get("description") or data), self.token)
            if code == 409:
                raise RuntimeError(
                    f"Telegram API 409 Conflict ({method}): обнаружен активный webhook или второй процесс getUpdates ({desc})"
                )
            raise RuntimeError(f"Telegram API error {code} ({method}): {desc}")
        return data["result"]

    def get_updates(self, offset: int | None = None, timeout: int = 0, limit: int = 100) -> list[dict]:
        params: dict = {"timeout": timeout, "limit": limit, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        return self.request("getUpdates", params=params, timeout=timeout + 20)

    def download_file(self, file_id: str) -> tuple[bytes, str]:
        info = self.request("getFile", params={"file_id": file_id}, timeout=30)
        file_path = info["file_path"]
        try:
            resp = self.session.get(f"{self.file_base_url}/{file_path}", timeout=90)
            resp.raise_for_status()
        except Exception as exc:
            raise RuntimeError(f"Сбой загрузки файла: {sanitize_secret(str(exc), self.token)}") from None
        if len(resp.content) > MAX_MEDIA_BYTES:
            raise RuntimeError("File is too big (>20 МБ)")
        ext = (Path(file_path).suffix or ".bin").lower()
        if ext not in ALLOWED_MEDIA_EXTS:
            ext = ".bin"
        return resp.content, ext

    # TG_SILENT_SEND_V1: поддержка беззвучной доставки в тихие часы (22:00-05:50 без сдвига графика)
    # TG_REPLY_MARKUP_V1: поддержка reply_markup (ReplyKeyboardMarkup) + беззвучный режим в 22:00-05:50
    def send_message(self, chat_id: int, text: str, disable_notification=None, reply_markup=None) -> None:
        try:
            silent = is_quiet_hours() if disable_notification is None else bool(disable_notification)
            payload = {"chat_id": chat_id, "text": sanitize_secret(text, self.token)[:4000]}
            if silent:
                payload["disable_notification"] = True
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            self.request("sendMessage", payload, timeout=15)
        except Exception as exc:
            log.warning("Не удалось отправить ответ в Telegram: %s", sanitize_secret(str(exc), self.token))

    def send_error_alert(self, chat_id: int | None, state: dict, alert_key: str, text: str) -> None:
        if chat_id is None:
            return
        alerts = state.setdefault("error_alerts", {})
        now = time.time()
        if now - float(alerts.get(alert_key, 0.0)) < ERROR_ALERT_COOLDOWN_SEC:
            return
        alerts[alert_key] = now
        if is_quiet_hours():
            q = state.setdefault("deferred_tg_notifications", [])
            q.append({"ts": datetime.now().astimezone().strftime("%d.%m.%Y %H:%M"), "text": sanitize_secret(text, self.token)[:1200]})
            state["deferred_tg_notifications"] = q[-30:]
            save_state(state)
            return
        save_state(state)
        self.send_message(chat_id, text)

    def audit_security(self, cfg: Config) -> dict:
        me = self.request("getMe", timeout=15)
        wh = self.request("getWebhookInfo", timeout=15)
        can_join_groups = bool(me.get("can_join_groups", False))
        supports_inline = bool(me.get("supports_inline_queries", False))
        webhook_url = str(wh.get("url") or "").strip()
        if cfg.ingest_mode == "telegram":
            webhook_ok = webhook_url == ""
        else:
            webhook_ok = bool(cfg.cf_buffer_url) and webhook_url.startswith(cfg.cf_buffer_url)
        private_lock_ok = cfg.allowed_chat_id is not None

        issues: list[str] = []
        if not private_lock_ok:
            issues.append("не задан TG_ALLOWED_CHAT_ID")
        if not webhook_ok:
            issues.append(f"несоответствие webhook для режима {cfg.ingest_mode}")
        if can_join_groups:
            issues.append("в BotFather разрешено добавление в группы (отключите через /setjoingroups -> Disable)")
        if supports_inline:
            issues.append("в BotFather включен inline-режим (при неиспользовании отключите через /setinline)")

        return {
            "username": me.get("username") or "",
            "can_join_groups": can_join_groups,
            "supports_inline_queries": supports_inline,
            "webhook_url": webhook_url,
            "webhook_ok": webhook_ok,
            "private_lock_ok": private_lock_ok,
            "issues": issues,
        }


def resolve_pending_media_path(filename: str) -> Path:
    p = PENDING_MEDIA_DIR / filename
    return p if p.exists() else (LEGACY_AUDIO_DIR / filename)


def extract_media_info(msg: dict) -> tuple[str, str, str] | None:
    if "voice" in msg:
        return "audio", msg["voice"]["file_id"], msg["voice"].get("mime_type") or "audio/ogg"
    if "audio" in msg:
        return "audio", msg["audio"]["file_id"], msg["audio"].get("mime_type") or "audio/mpeg"
    if "video_note" in msg:
        return "audio", msg["video_note"]["file_id"], "video/mp4"
    if "photo" in msg and isinstance(msg["photo"], list) and msg["photo"]:
        return "image", msg["photo"][-1]["file_id"], "image/jpeg"
    if "document" in msg:
        doc = msg["document"]
        mime = (doc.get("mime_type") or "").lower()
        fname = (doc.get("file_name") or "").lower()
        if mime.startswith("audio/") or fname.endswith((".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav")):
            return "audio", doc["file_id"], (mime if mime.startswith("audio/") else "audio/ogg")
        if mime.startswith("image/") or fname.endswith((".jpg", ".jpeg", ".png", ".webp")):
            return "image", doc["file_id"], (mime if mime.startswith("image/") else "image/jpeg")
        if mime == "application/pdf" or fname.endswith(".pdf"):
            return "document", doc["file_id"], "application/pdf"
        if mime.startswith("text/") or fname.endswith((".txt", ".md", ".csv", ".json")):
            return "text_doc", doc["file_id"], "text/plain"
        return "unsupported_doc", "", (mime or "application/octet-stream")
    return None


def parse_telegram_message(uid: int, msg: dict, cfg: Config) -> dict | None:
    text = (msg.get("text") or msg.get("caption") or "").strip()
    media = extract_media_info(msg)
    # TG_NAV_DIARY_FIREWALL_V3: кнопки меню, pending-ввод и авто-триггеры идут в _capture_concierge_cmd с полным /ack
    if not media and text:
        try:
            from bricks.tg_nav_menu import is_nav_or_command_text
            if is_nav_or_command_text(text):
                return None
        except Exception:
            pass
    if not media and (not text or text.startswith("/")):
        return None

    msg_ts = int(msg["date"])
    eff_ts = msg_ts
    fwd_date_str = None
    fwd_origin = msg.get("forward_origin")
    if isinstance(fwd_origin, dict) and fwd_origin.get("date"):
        fwd_ts = int(fwd_origin["date"])
        fwd_local = datetime.fromtimestamp(fwd_ts, tz=timezone.utc).astimezone()
        fwd_date_str = fwd_local.strftime(f"{cfg.date_format} %H:%M")
        if cfg.use_forward_origin_date and 0 < (msg_ts - fwd_ts) <= (MAX_FORWARD_RESCUE_DAYS * 86400):
            eff_ts = fwd_ts

    eff_local = datetime.fromtimestamp(eff_ts, tz=timezone.utc).astimezone()
    logical_day = (eff_local - timedelta(hours=cfg.day_cutoff_hour)).date()
    return {
        "update_id": uid,
        "logical_day": logical_day.isoformat(),
        "time_str": eff_local.strftime("%H:%M"),
        "text": "" if text.startswith("/") else text,
        "media_kind": media[0] if media else None,
        "media_file_id": media[1] if media else None,
        "media_mime": media[2] if media else None,
        "media_file": None,
        "media_name": (msg.get("document") or {}).get("file_name") or "",
        "forwarded_date": fwd_date_str,
    }


def peek_waiting_count(bot: TelegramBotClient, cfg: Config, state: dict) -> int:
    if cfg.ingest_mode == "cloudflare":
        if not cfg.cf_buffer_url or not cfg.cf_api_key:
            return 0
        s = _make_session()
        try:
            r = s.get(f"{cfg.cf_buffer_url}/pull", headers={"Authorization": f"Bearer {cfg.cf_api_key}"}, timeout=20)
            r.raise_for_status()
            return len(r.json().get("items", []))
        finally:
            s.close()
    offset = (state["last_update_id"] + 1) if state["last_update_id"] else None
    return len(bot.get_updates(offset=offset, timeout=0, limit=100))


def _pull_from_cloudflare(bot: TelegramBotClient, cfg: Config, state: dict) -> int:
    if not cfg.cf_buffer_url or not cfg.cf_api_key:
        raise RuntimeError("Режим INGEST_MODE=cloudflare требует заполненных CF_BUFFER_URL и CF_API_KEY в .env.")
    PENDING_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    headers = {"Authorization": f"Bearer {cfg.cf_api_key}"}
    seen = set(state["seen_update_ids"])
    s = _make_session()
    pulled = 0
    try:
        while True:
            resp = s.get(f"{cfg.cf_buffer_url}/pull", headers=headers, timeout=30)
            resp.raise_for_status()
            entries = resp.json().get("items", [])
            if not entries:
                break
            ack_ids: list[int] = []
            aborted = False
            for entry in entries:
                upd = entry.get("update") or entry
                uid = int(upd["update_id"])
                if uid in seen:
                    ack_ids.append(uid)
                    continue
                msg = upd.get("message")
                auth_ok, auth_reason = is_authorized_message(msg, cfg)
                if not auth_ok:
                    if msg is not None:
                        _record_security_block(bot, cfg, state, uid, auth_reason)
                    seen.add(uid)
                    ack_ids.append(uid)
                    continue
                item = parse_telegram_message(uid, msg, cfg)
                if item is None:
                    _capture_concierge_cmd(msg, state)
                    seen.add(uid)
                    ack_ids.append(uid)
                    continue
                if item["media_file_id"]:
                    try:
                        raw, ext = None, entry.get("media_ext") or ".bin"
                        if entry.get("has_media_blob"):
                            mr = s.get(f"{cfg.cf_buffer_url}/media/{uid}", headers=headers, timeout=90)
                            if mr.status_code == 200 and mr.content:
                                raw = mr.content
                        if raw is None:
                            raw, ext = bot.download_file(item["media_file_id"])
                        if ext == ".bin":
                            ext = ".txt" if item["media_kind"] == "text_doc" else (".pdf" if item["media_kind"] == "document" else (".jpg" if item["media_kind"] == "image" else ".ogg"))
                        fname = f"upd_{uid}{ext}"
                        tmp_f = PENDING_MEDIA_DIR / f".{fname}.tmp"
                        tmp_f.write_bytes(raw)
                        tmp_f.replace(PENDING_MEDIA_DIR / fname)
                        item["media_file"] = fname
                        if item["media_kind"] == "image":
                            p_dt, p_tm, p_src = extract_photo_capture_dt(item.get("media_name") or fname, raw, None)
                            if p_dt is not None:
                                item["photo_date"] = p_dt.strftime(cfg.date_format)
                                item["photo_time"] = p_tm
                                item["photo_date_source"] = p_src
                    except Exception as exc:
                        log.error("Сбой загрузки медиа update=%d из Cloudflare/Telegram: %s", uid, sanitize_secret(str(exc), cfg.bot_token))
                        aborted = True
                        break
                item.pop("media_file_id", None)
                state["pending"].append(item)
                seen.add(uid)
                ack_ids.append(uid)
                pulled += 1
            if ack_ids:
                state["seen_update_ids"] = list(seen)
                state["last_update_id"] = max(state["last_update_id"], max(ack_ids))
                save_state(state)
                s.post(f"{cfg.cf_buffer_url}/ack", headers=headers, json={"update_ids": ack_ids}, timeout=30).raise_for_status()
            if aborted or len(entries) < 100:
                break
    finally:
        s.close()
    return pulled


def pull_to_spool(bot: TelegramBotClient, cfg: Config, state: dict) -> int:
    if cfg.ingest_mode == "cloudflare":
        return _pull_from_cloudflare(bot, cfg, state)

    PENDING_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    seen = set(state["seen_update_ids"])
    pulled = 0
    while True:
        offset = (state["last_update_id"] + 1) if state["last_update_id"] else None
        updates = bot.get_updates(offset=offset, timeout=0, limit=100)
        if not updates:
            break
        batch_max = state["last_update_id"]
        aborted = False
        for upd in updates:
            uid = int(upd["update_id"])
            if uid in seen:
                batch_max = max(batch_max, uid)
                continue
            msg = upd.get("message")
            auth_ok, auth_reason = is_authorized_message(msg, cfg)
            if not auth_ok:
                if msg is not None:
                    _record_security_block(bot, cfg, state, uid, auth_reason)
                seen.add(uid)
                batch_max = max(batch_max, uid)
                continue
            item = parse_telegram_message(uid, msg, cfg)
            if item is None:
                _capture_concierge_cmd(msg, state)
                seen.add(uid)
                batch_max = max(batch_max, uid)
                continue
            if item["media_file_id"]:
                try:
                    raw, ext = bot.download_file(item["media_file_id"])
                    if ext == ".bin":
                        ext = ".pdf" if item["media_kind"] == "document" else (".jpg" if item["media_kind"] == "image" else ".ogg")
                    fname = f"upd_{uid}{ext}"
                    tmp_f = PENDING_MEDIA_DIR / f".{fname}.tmp"
                    tmp_f.write_bytes(raw)
                    tmp_f.replace(PENDING_MEDIA_DIR / fname)
                    item["media_file"] = fname
                    if item["media_kind"] == "image":
                        p_dt_l, p_tm_l, p_src_l = extract_photo_capture_dt(item.get("media_name") or fname, raw, None)
                        if p_dt_l is not None:
                            item["photo_date"] = p_dt_l.strftime(cfg.date_format)
                            item["photo_time"] = p_tm_l
                            item["photo_date_source"] = p_src_l
                except Exception as exc:
                    if "file is too big" in str(exc).lower():
                        bot.send_error_alert(cfg.allowed_chat_id, state, "too_big", "⚠️ Файл превышает 20 МБ (лимит Telegram-ботов) - разбейте запись.")
                        if not item["text"]:
                            seen.add(uid)
                            batch_max = max(batch_max, uid)
                            continue
                    else:
                        log.error("Сбой скачивания update=%d (оставляю в Telegram): %s", uid, exc)
                        aborted = True
                        break
            item.pop("media_file_id", None)
            state["pending"].append(item)
            seen.add(uid)
            batch_max = max(batch_max, uid)
            pulled += 1
        if batch_max > state["last_update_id"]:
            state["seen_update_ids"] = list(seen)
            state["last_update_id"] = batch_max
            save_state(state)
            bot.get_updates(offset=batch_max + 1, timeout=0, limit=1)
        if aborted or len(updates) < 100:
            break
    return pulled

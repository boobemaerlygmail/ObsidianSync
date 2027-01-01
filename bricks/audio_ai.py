from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import NO_WINDOW, Config, find_tool, log, sanitize_secret

INLINE_PAYLOAD_LIMIT_BYTES = 15 * 1024 * 1024
GEMINI_HTTP_TIMEOUT_MS = 180_000
TRANSIENT_GEMINI_CODES = {408, 429, 500, 502, 503, 504}
FATAL_GEMINI_CODES = {400, 401, 402, 403}
PAUSE_STATE_PATH = BASE_DIR / "handoff" / "gemini_quota_pause.json"

RETRY_HMS_RE = re.compile(
    r"retry\s+in\s+(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s",
    flags=re.IGNORECASE,
)
DAILY_QUOTA_RE = re.compile(
    r"(?:free_tier_requests|requests\s+per\s+day|PerDay|limit:\s*0|billing\s+details|exceeded\s+your\s+current\s+quota)",
    flags=re.IGNORECASE,
)
DEFAULT_DAILY_PAUSE_SEC = 3600
DEFAULT_402_PAUSE_SEC = 21600
MAX_SHORT_RETRY_WAIT_SEC = 45.0

T = TypeVar("T", bound=BaseModel)


class FatalGeminiError(RuntimeError):
    pass


def _load_pause_state() -> dict:
    if not PAUSE_STATE_PATH.exists():
        return {"models": {}}
    try:
        data = json.loads(PAUSE_STATE_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("models"), dict):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"models": {}}


def _save_pause_state(data: dict) -> None:
    PAUSE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_qpause_", suffix=".json", dir=str(PAUSE_STATE_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, str(PAUSE_STATE_PATH))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def parse_retry_delay_sec(err_text: str) -> float | None:
    m = RETRY_HMS_RE.search(err_text or "")
    if not m:
        return None
    hrs = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = float(m.group(3) or 0.0)
    total = hrs * 3600 + mins * 60 + secs
    return total if total > 0 else None


def is_daily_or_billing_quota(err_text: str, retry_sec: float | None) -> bool:
    if retry_sec is not None and retry_sec > 120:
        return True
    return bool(DAILY_QUOTA_RE.search(err_text or ""))


def get_model_pause_info(model_name: str, now_ts: float | None = None) -> dict | None:
    now = now_ts if now_ts is not None else time.time()
    state = _load_pause_state()
    entry = state["models"].get(model_name)
    if not isinstance(entry, dict):
        return None
    until_ts = float(entry.get("until_ts") or 0)
    if until_ts <= now:
        return None
    return entry


def set_model_pause(model_name: str, wait_sec: float, reason: str, code: int | None = None) -> None:
    now = time.time()
    until_ts = now + max(60.0, float(wait_sec))
    until_dt = datetime.fromtimestamp(until_ts).strftime("%d.%m.%Y %H:%M")
    state = _load_pause_state()
    state["models"][model_name] = {
        "until_ts": until_ts,
        "until_str": until_dt,
        "code": code,
        "reason": sanitize_secret(reason)[:300],
        "set_at": datetime.fromtimestamp(now).strftime("%d.%m.%Y %H:%M:%S"),
    }
    _save_pause_state(state)


def clear_quota_pauses() -> None:
    if PAUSE_STATE_PATH.exists():
        PAUSE_STATE_PATH.unlink()


def preprocess_audio(audio_path: Path, orig_mime: str) -> tuple[bytes, str, str]:
    raw_bytes = audio_path.read_bytes()
    orig_ext = audio_path.suffix or ".ogg"
    ffmpeg_bin = find_tool("ffmpeg")
    if not ffmpeg_bin:
        log.warning("FFmpeg не найден - отправляю исходный файл.")
        return raw_bytes, orig_mime, orig_ext

    af = "highpass=f=100,lowpass=f=7500,afftdn=nr=10:nf=-35,dynaudnorm=f=150:g=15:p=0.9:m=8.0:s=5"
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "clean.mp3"
        cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(audio_path), "-vn", "-af", af,
            "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "48k", str(out_path),
        ]
        try:
            subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=NO_WINDOW)
            out_bytes = out_path.read_bytes()
            return (out_bytes, "audio/mpeg", ".mp3") if len(out_bytes) > 1024 else (raw_bytes, orig_mime, orig_ext)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            err = getattr(exc, "stderr", b"")
            log.warning("Сбой FFmpeg (%s) - отправляю исходный файл.", err.decode("utf-8", errors="ignore").strip() if isinstance(err, bytes) else exc)
            return raw_bytes, orig_mime, orig_ext


def create_gemini_client(cfg: Config, timeout_ms: int = GEMINI_HTTP_TIMEOUT_MS) -> genai.Client:
    return genai.Client(api_key=cfg.gemini_api_key, http_options=types.HttpOptions(timeout=timeout_ms))


def wait_for_file_active(gemini: genai.Client, uploaded_file, timeout_sec: int = 120):
    deadline = time.monotonic() + timeout_sec
    cur = uploaded_file
    while True:
        st_name = getattr(getattr(cur, "state", None), "name", None) or str(getattr(cur, "state", ""))
        if st_name == "ACTIVE":
            return cur
        if st_name == "FAILED":
            raise RuntimeError(f"Gemini Files API отклонил файл {cur.name}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Таймаут обработки файла {cur.name} ({st_name})")
        time.sleep(2)
        cur = gemini.files.get(name=cur.name)


def optional_stt_prepass(gemini: genai.Client, stt_model: str, audio_part, prompt_text: str = "") -> str:
    p_info = get_model_pause_info(stt_model)
    if p_info:
        log.warning("STT prepass (%s) пропущен - активна пауза квоты до %s.", stt_model, p_info.get("until_str"))
        return ""
    instruction = prompt_text.strip() or "Точно расшифруй русскую речь на аудио:"
    try:
        resp = gemini.models.generate_content(model=stt_model, contents=[instruction, audio_part])
        try:
            from bricks.token_optimizer import log_gemini_usage
            log_gemini_usage(stt_model, 'STTPrepass', resp, 'stt')
        except Exception:
            pass
        return (resp.text or "").strip()
    except genai_errors.APIError as exc:
        code = getattr(exc, "code", None)
        err_s = sanitize_secret(str(exc))
        if code == 402:
            set_model_pause(stt_model, DEFAULT_402_PAUSE_SEC, "HTTP 402 (исчерпаны кредиты)", code=402)
        elif code == 429:
            r_sec = parse_retry_delay_sec(err_s)
            if is_daily_or_billing_quota(err_s, r_sec):
                set_model_pause(stt_model, (r_sec + 60) if r_sec else DEFAULT_DAILY_PAUSE_SEC, "HTTP 429 (суточная квота)", code=429)
        log.warning("STT prepass (%s) не удался (HTTP %s): %s", stt_model, code, err_s)
        return ""
    except Exception as exc:
        log.warning("STT prepass (%s) не удался: %s", stt_model, sanitize_secret(str(exc)))
        return ""


_BYPASS_AI_GATEWAY = False


def call_gemini_structured(gemini: genai.Client, cfg: Config, system_prompt: str, contents: list, schema_cls: type[T]) -> T:
    # AI_GATEWAY_HOOK_V80: прозрачная маршрутизация не-Gemini провайдеров (OpenAI/OpenRouter/Ollama/Mock)
    if not _BYPASS_AI_GATEWAY:
        try:
            from bricks.ai_gateway import AIProviderConfig, get_ai_gateway
            _pcfg_gw = AIProviderConfig.resolve(cfg=cfg)
            if _pcfg_gw.provider != "gemini":
                return get_ai_gateway(cfg=cfg).generate_structured(system_prompt, contents, schema_cls, cfg=cfg)
        except ImportError:
            pass
    # TOKEN_OPT_ROUTING_V1: умная маршрутизация моделей (flash для рутины, hydrogen для стратегии)
    route_tier = 'default'
    try:
        from bricks.token_optimizer import choose_model_chain
        models, route_tier = choose_model_chain(cfg, getattr(schema_cls, '__name__', ''), system_prompt, contents)
    except Exception:
        models = [cfg.gemini_model]
        if cfg.gemini_fallback_model and cfg.gemini_fallback_model != cfg.gemini_model:
            models.append(cfg.gemini_fallback_model)

    last_err: Exception | None = None
    paused_notes: list[str] = []

    for model_name in models:
        p_info = get_model_pause_info(model_name)
        if p_info:
            note = f"{model_name} на паузе до {p_info.get('until_str')} ({p_info.get('reason')})"
            paused_notes.append(note)
            log.warning("[CIRCUIT_BREAKER] Пропуск %s.", note)
            continue

        for attempt in range(1, 4):
            try:
                kwargs: dict = {
                    "system_instruction": system_prompt,
                    "response_mime_type": "application/json",
                    "response_schema": schema_cls,
                }
                if model_name.startswith(("gemini-4", "gemini-3")):
                    # THINKING_LEVEL_ENUM_SAFE_V2
                    eff_think = cfg.thinking_level
                    try:
                        from bricks.token_optimizer import choose_thinking_level
                        eff_think = choose_thinking_level(cfg, model_name, route_tier)
                        if hasattr(types, 'ThinkingLevel') and isinstance(eff_think, str) and hasattr(types.ThinkingLevel, eff_think.upper()):
                            eff_think = getattr(types.ThinkingLevel, eff_think.upper())
                    except Exception:
                        eff_think = cfg.thinking_level
                    kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=eff_think)
                else:
                    kwargs["temperature"] = 0.2

                resp = gemini.models.generate_content(model=model_name, contents=contents, config=types.GenerateContentConfig(**kwargs))
                try:
                    from bricks.token_optimizer import log_gemini_usage
                    log_gemini_usage(model_name, getattr(schema_cls, '__name__', ''), resp, route_tier)
                except Exception:
                    pass
                parsed = getattr(resp, "parsed", None)
                if isinstance(parsed, schema_cls):
                    return parsed
                raw = (getattr(resp, "text", None) or "").strip()
                if raw:
                    return schema_cls.model_validate_json(raw)
                reason = str(resp.candidates[0].finish_reason) if getattr(resp, "candidates", None) else "UNKNOWN"
                log.warning("Модель %s вернула пустой ответ (%s) -> резервная.", model_name, reason)
                break
            except genai_errors.APIError as exc:
                last_err = exc
                code = getattr(exc, "code", None)
                err_s = sanitize_secret(str(exc))

                if code == 402:
                    set_model_pause(model_name, DEFAULT_402_PAUSE_SEC, "HTTP 402 (исчерпаны предоплаченные кредиты)", code=402)
                    log.warning("[CIRCUIT_BREAKER] %s вернула HTTP 402 -> пауза 6 ч, переключение на резервную.", model_name)
                    paused_notes.append(f"{model_name} (HTTP 402 - нет кредитов)")
                    break

                _is_vpn_geo = (code == 400 and 'location is not supported' in err_s.lower())
                if code in FATAL_GEMINI_CODES and not _is_vpn_geo:
                    raise FatalGeminiError(f"Фатальная ошибка Gemini ({code}): {err_s}") from None

                if code == 404:
                    log.warning("Модель %s недоступна (404) -> резервная.", model_name)
                    break

                if code == 429:
                    retry_sec = parse_retry_delay_sec(err_s)
                    if is_daily_or_billing_quota(err_s, retry_sec):
                        pause_s = (retry_sec + 60.0) if retry_sec else DEFAULT_DAILY_PAUSE_SEC
                        until_s = datetime.fromtimestamp(time.time() + pause_s).strftime("%d.%m.%Y %H:%M")
                        set_model_pause(model_name, pause_s, "HTTP 429 (исчерпана суточная квота Free Tier / биллинг)", code=429)
                        log.warning("[CIRCUIT_BREAKER] %s исчерпала суточную квоту (429) -> пауза до %s, без повторов.", model_name, until_s)
                        paused_notes.append(f"{model_name} (429 до {until_s})")
                        break
                    wait_s = min(MAX_SHORT_RETRY_WAIT_SEC, max(4.0 * (2 ** (attempt - 1)), (retry_sec or 0.0) + 1.0))
                    log.warning("Минутный лимит %s (HTTP 429, попытка %d/3). Пауза %.1f с...", model_name, attempt, wait_s)
                    time.sleep(wait_s)
                    continue

                # SMART_TRANSIENT_RETRY_V1: 2 попытки на 503/504 без холостого sleep после последней, 3 на VPN-400, быстрый переход при таймауте
                if code in TRANSIENT_GEMINI_CODES or _is_vpn_geo:
                    _max_tr = 3 if _is_vpn_geo else 2
                    if attempt < _max_tr:
                        wait_s = 4 * (2 ** (attempt - 1))
                        log.warning("Временная ошибка %s (HTTP %s, попытка %d/%d). Пауза %d с...", model_name, code, attempt, _max_tr, wait_s)
                        time.sleep(wait_s)
                        continue
                    log.warning("Временная ошибка %s (HTTP %s, попытка %d/%d) -> переход на резервную модель.", model_name, code, attempt, _max_tr)
                    break
                raise
            except Exception as exc:
                last_err = exc
                _exc_low = str(exc).lower()
                if isinstance(exc, TimeoutError) or ('timed out' in _exc_low) or ('timeout' in _exc_low):
                    log.warning("Таймаут ответа %s (попытка %d/3): %s -> быстрый переход на резервную модель.", model_name, attempt, sanitize_secret(str(exc)))
                    break
                if attempt < 2:
                    wait_s = 4 * attempt
                    log.warning("Сбой разбора/сети %s (попытка %d/2): %s", model_name, attempt, sanitize_secret(str(exc)))
                    time.sleep(wait_s)
                    continue
                log.warning("Сбой разбора/сети %s (попытка %d/2): %s -> переход на резервную модель.", model_name, attempt, sanitize_secret(str(exc)))
                break

    if paused_notes and last_err is None:
        raise FatalGeminiError("Пауза квоты Gemini (Circuit Breaker): " + "; ".join(paused_notes))
    if paused_notes and isinstance(last_err, genai_errors.APIError) and getattr(last_err, "code", None) in (402, 429):
        raise FatalGeminiError("Квота/кредиты Gemini исчерпаны (включена пауза): " + "; ".join(paused_notes))
    raise RuntimeError(f"Не удалось получить ответ Gemini. Последняя ошибка: {sanitize_secret(str(last_err))}")


def _run_selftest() -> None:
    d1 = parse_retry_delay_sec("Please retry in 3h16m42.145s.")
    assert d1 is not None and abs(d1 - (3 * 3600 + 16 * 60 + 42.145)) < 0.01
    d2 = parse_retry_delay_sec("Please retry in 14.5s.")
    assert d2 is not None and abs(d2 - 14.5) < 0.01
    assert is_daily_or_billing_quota("generate_content_free_tier_requests, limit: 20", d1) is True
    assert is_daily_or_billing_quota("Rate limit per minute", 12.0) is False

    global PAUSE_STATE_PATH
    orig_path = PAUSE_STATE_PATH
    with tempfile.TemporaryDirectory() as td:
        PAUSE_STATE_PATH = Path(td) / "test_pause.json"
        assert get_model_pause_info("gemini-4-hydrogen") is None
        set_model_pause("gemini-4-hydrogen", 120, "тест 402", code=402)
        info = get_model_pause_info("gemini-4-hydrogen")
        assert info is not None and info["code"] == 402
        clear_quota_pauses()
        assert get_model_pause_info("gemini-4-hydrogen") is None
    PAUSE_STATE_PATH = orig_path
    print("[SELFTEST audio_ai] PASS (разбор retryDelay, детектор суточной квоты 429/402 и Circuit Breaker OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Управление Circuit Breaker квот Gemini в audio_ai.py")
    ap.add_argument("--selftest", action="store_true", help="Запустить встроенные проверки")
    ap.add_argument("--status", action="store_true", help="Показать текущие паузы моделей")
    ap.add_argument("--clear-pause", action="store_true", help="Сбросить все активные паузы квот")
    args = ap.parse_args()

    if args.selftest:
        _run_selftest()
        return
    if args.clear_pause:
        clear_quota_pauses()
        print("[AUDIO_AI] Все паузы квот сброшены.", flush=True)
        return
    if args.status:
        st = _load_pause_state()
        models = st.get("models") or {}
        if not models:
            print("[AUDIO_AI] Активных пауз квот нет.", flush=True)
        else:
            now = time.time()
            for m_name, info in models.items():
                active = float(info.get("until_ts") or 0) > now
                print(f"  – {m_name}: {'АКТИВНА' if active else 'истекла'} до {info.get('until_str')} | {info.get('reason')}", flush=True)


if __name__ == "__main__":
    main()
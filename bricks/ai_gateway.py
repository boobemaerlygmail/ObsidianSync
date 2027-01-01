from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional, Type, TypeVar

from pydantic import BaseModel

# ==============================================================================
# AI_GATEWAY v1.0 (Этап 3 - Универсальный Model Provider Interface, 0 PII)
# Поддержка любого ИИ-провайдера без правки прикладных модулей:
#   - gemini            (штатный контур через bricks/audio_ai.py + Circuit Breaker)
#   - openai_compatible (OpenAI, OpenRouter, DeepSeek, Groq, локальный Ollama/vLLM)
#   - mock              (детерминированный офлайн-провайдер для тестов за 0 токенов)
# Встроенный Privacy Gate класса A (маскировка/блокировка секретов до отправки).
# ==============================================================================

PIPE = chr(124)
T = TypeVar("T", bound=BaseModel)


def _alt(parts: list[str]) -> str:
    return "(?:" + PIPE.join(parts) + ")"


CLASS_A_SECRET_PATTERNS = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b"), "[MASKED_GEMINI_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{20,}\b"), "[MASKED_API_KEY]"),
    (re.compile(r"\bbot\d{7,12}:[A-Za-z0-9_\-]{20,}\b"), "[MASKED_TG_TOKEN]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"), "[MASKED_TG_TOKEN]"),
    (re.compile(r"\b" + _alt(["hsk_", "hch-", r"AQ\."]) + r"[0-9A-Za-z_\-\.]{18,}\b"), "[MASKED_TOKEN]"),
    (re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b"), "[MASKED_CARD]"),
    (re.compile(r"(?i)(?:паспорт\w*[^0-9\n]{0,20})\d{2}\s?\d{2}\s?\d{6}"), "[MASKED_PASSPORT]"),
    (re.compile(r"(?i)(" + PIPE.join(["password", "passwd", "пароль", "seed phrase", "private_key"]) + r")\s*[:=]\s*\S+"), r"\1=[MASKED_SECRET]"),
)


class PrivacyGateError(RuntimeError):
    pass


@dataclass
class AIProviderConfig:
    provider: str = "gemini"
    model: str = ""
    fallback_models: list[str] = field(default_factory=list)
    base_url: str = ""
    api_key: str = ""
    timeout_sec: int = 120
    temperature: float = 0.2
    block_class_a_external: bool = True
    privacy_mode: str = "mask"  # "mask" или "block"

    @classmethod
    def resolve(cls, cfg: Any = None, profile: Optional[dict[str, Any]] = None) -> "AIProviderConfig":
        prof = profile
        if prof is None:
            try:
                from bricks.product_core_config import load_unified_product_profile
                prof = load_unified_product_profile()
            except Exception:
                prof = {}

        ai_cfg = (prof.get("ai_provider") or {}) if isinstance(prof, dict) else {}
        priv_cfg = (prof.get("privacy") or {}) if isinstance(prof, dict) else {}

        provider = (os.getenv("AI_PROVIDER") or str(ai_cfg.get("provider") or "gemini")).strip().lower()
        base_url = (os.getenv("AI_BASE_URL") or str(ai_cfg.get("base_url") or "")).strip()
        api_key = (
            os.getenv("AI_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or str(getattr(cfg, "gemini_api_key", "") or "")
        ).strip()
        model = (
            os.getenv("AI_MODEL")
            or str(ai_cfg.get("model") or "")
            or str(getattr(cfg, "gemini_model", "") or "")
        ).strip()

        fb = [str(m).strip() for m in (ai_cfg.get("fallback_models") or []) if str(m).strip()]
        cfg_fb = str(getattr(cfg, "gemini_fallback_model", "") or "").strip()
        if cfg_fb and cfg_fb not in fb:
            fb.append(cfg_fb)

        return cls(
            provider=provider or "gemini",
            model=model or "gemini-3.8-flash",
            fallback_models=fb,
            base_url=base_url,
            api_key=api_key,
            timeout_sec=int(ai_cfg.get("timeout_sec") or 120),
            temperature=float(ai_cfg.get("temperature") if ai_cfg.get("temperature") is not None else 0.2),
            block_class_a_external=bool(priv_cfg.get("block_class_a_external_send", True)),
            privacy_mode=str(ai_cfg.get("privacy_mode") or "mask").strip().lower(),
        )


def apply_privacy_gate_to_text(text: str, block_enabled: bool = True, mode: str = "mask") -> tuple[str, int]:
    if not text or not block_enabled:
        return text, 0
    hits = 0
    out = text
    for rx, repl in CLASS_A_SECRET_PATTERNS:
        out, n = rx.subn(repl, out)
        hits += n
    if hits > 0 and mode == "block":
        raise PrivacyGateError(f"Privacy Gate Class A: обнаружено секретов ({hits}) - отправка во внешнее API заблокирована")
    return out, hits


def apply_privacy_gate_to_contents(contents: list[Any], block_enabled: bool = True, mode: str = "mask") -> tuple[list[Any], int]:
    if not block_enabled:
        return list(contents or []), 0
    safe_list: list[Any] = []
    total_hits = 0
    for item in (contents or []):
        if isinstance(item, str):
            clean_s, n = apply_privacy_gate_to_text(item, block_enabled=True, mode=mode)
            total_hits += n
            safe_list.append(clean_s)
        else:
            safe_list.append(item)
    return safe_list, total_hits


def _strip_json_fences(raw_text: str) -> str:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _contents_to_plain_text(contents: list[Any]) -> str:
    chunks: list[str] = []
    for item in (contents or []):
        if isinstance(item, str):
            chunks.append(item)
        else:
            chunks.append(f"[Вложение типа {type(item).__name__}: передаётся нативно только в мультимодальный провайдер]")
    return "\n\n".join(chunks)


class BaseAIProvider(ABC):
    name: str = "base"

    @abstractmethod
    def generate_structured(
        self,
        system_prompt: str,
        contents: list[Any],
        schema_cls: Type[T],
        cfg: Any = None,
    ) -> T:
        raise NotImplementedError

    @abstractmethod
    def generate_text(
        self,
        system_prompt: str,
        contents: list[Any],
        cfg: Any = None,
    ) -> str:
        raise NotImplementedError


class GeminiProvider(BaseAIProvider):
    name = "gemini"

    def __init__(self, pcfg: AIProviderConfig, gemini_client: Any = None):
        self.pcfg = pcfg
        self._client = gemini_client

    def _get_client(self, cfg: Any) -> Any:
        if self._client is not None:
            return self._client
        from bricks.audio_ai import create_gemini_client
        self._client = create_gemini_client(cfg)
        return self._client

    def generate_structured(
        self,
        system_prompt: str,
        contents: list[Any],
        schema_cls: Type[T],
        cfg: Any = None,
    ) -> T:
        import bricks.audio_ai as audio_ai
        client = self._get_client(cfg)
        prev_flag = getattr(audio_ai, "_BYPASS_AI_GATEWAY", False)
        audio_ai._BYPASS_AI_GATEWAY = True
        try:
            return audio_ai.call_gemini_structured(client, cfg, system_prompt, contents, schema_cls)
        finally:
            audio_ai._BYPASS_AI_GATEWAY = prev_flag

    def generate_text(
        self,
        system_prompt: str,
        contents: list[Any],
        cfg: Any = None,
    ) -> str:
        from google.genai import types
        client = self._get_client(cfg)
        model_name = self.pcfg.model or getattr(cfg, "gemini_model", "gemini-3.8-flash")
        resp = client.models.generate_content(
            model=model_name,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.pcfg.temperature,
            ),
        )
        return (getattr(resp, "text", None) or "").strip()


class OpenAICompatibleProvider(BaseAIProvider):
    name = "openai_compatible"

    def __init__(self, pcfg: AIProviderConfig):
        self.pcfg = pcfg

    def _post_chat(self, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        base = (self.pcfg.base_url or ("https://" + "api.openai.com/v1")).rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.pcfg.model or "gpt-4o-mini",
            "messages": messages,
            "temperature": self.pcfg.temperature,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {"Content-Type": "application/json"}
        if self.pcfg.api_key:
            headers["Authorization"] = f"Bearer {self.pcfg.api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.pcfg.timeout_sec) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"OpenAI-compatible HTTP {exc.code}: {err_body}") from None
        except Exception as exc:
            raise RuntimeError(f"OpenAI-compatible сетевой сбой: {exc}") from None

        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible API вернул пустой список choices")
        return str((choices[0].get("message") or {}).get("content") or "").strip()

    def generate_structured(
        self,
        system_prompt: str,
        contents: list[Any],
        schema_cls: Type[T],
        cfg: Any = None,
    ) -> T:
        schema_json = json.dumps(schema_cls.model_json_schema(), ensure_ascii=False)
        sys_full = (
            (system_prompt or "").strip()
            + "\n\nВерни строго валидный JSON, соответствующий этой JSON Schema:\n"
            + schema_json
        )
        user_txt = _contents_to_plain_text(contents)
        raw = self._post_chat(
            [
                {"role": "system", "content": sys_full},
                {"role": "user", "content": user_txt},
            ],
            json_mode=True,
        )
        return schema_cls.model_validate_json(_strip_json_fences(raw))

    def generate_text(
        self,
        system_prompt: str,
        contents: list[Any],
        cfg: Any = None,
    ) -> str:
        return self._post_chat(
            [
                {"role": "system", "content": system_prompt or ""},
                {"role": "user", "content": _contents_to_plain_text(contents)},
            ],
            json_mode=False,
        )


class MockProvider(BaseAIProvider):
    name = "mock"

    def __init__(self, canned_json: Optional[dict[str, Any]] = None, canned_text: str = "MOCK_OK"):
        self.canned_json = canned_json or {}
        self.canned_text = canned_text

    def generate_structured(
        self,
        system_prompt: str,
        contents: list[Any],
        schema_cls: Type[T],
        cfg: Any = None,
    ) -> T:
        return schema_cls.model_validate(self.canned_json)

    def generate_text(
        self,
        system_prompt: str,
        contents: list[Any],
        cfg: Any = None,
    ) -> str:
        return self.canned_text


class AIGateway:
    def __init__(self, provider: BaseAIProvider, pcfg: AIProviderConfig):
        self.provider = provider
        self.pcfg = pcfg

    def _audit(self, event_type: str, details: dict[str, Any]) -> None:
        try:
            from bricks.local_db import log_audit
            log_audit(event_type, details)
        except Exception:
            pass

    def generate_structured(
        self,
        system_prompt: str,
        contents: list[Any],
        schema_cls: Type[T],
        cfg: Any = None,
    ) -> T:
        safe_sys, hits_sys = apply_privacy_gate_to_text(
            system_prompt or "",
            block_enabled=self.pcfg.block_class_a_external,
            mode=self.pcfg.privacy_mode,
        )
        safe_cnt, hits_cnt = apply_privacy_gate_to_contents(
            contents,
            block_enabled=self.pcfg.block_class_a_external,
            mode=self.pcfg.privacy_mode,
        )
        total_masked = hits_sys + hits_cnt
        if total_masked > 0:
            self._audit("ai_gateway_privacy_mask", {"provider": self.provider.name, "masked_count": total_masked, "schema": schema_cls.__name__})
        res = self.provider.generate_structured(safe_sys, safe_cnt, schema_cls, cfg=cfg)
        self._audit("ai_gateway_call", {"provider": self.provider.name, "model": self.pcfg.model, "schema": schema_cls.__name__, "masked": total_masked})
        return res

    def generate_text(
        self,
        system_prompt: str,
        contents: list[Any],
        cfg: Any = None,
    ) -> str:
        safe_sys, hits_sys = apply_privacy_gate_to_text(
            system_prompt or "",
            block_enabled=self.pcfg.block_class_a_external,
            mode=self.pcfg.privacy_mode,
        )
        safe_cnt, hits_cnt = apply_privacy_gate_to_contents(
            contents,
            block_enabled=self.pcfg.block_class_a_external,
            mode=self.pcfg.privacy_mode,
        )
        total_masked = hits_sys + hits_cnt
        if total_masked > 0:
            self._audit("ai_gateway_privacy_mask", {"provider": self.provider.name, "masked_count": total_masked, "schema": "text"})
        out = self.provider.generate_text(safe_sys, safe_cnt, cfg=cfg)
        self._audit("ai_gateway_call", {"provider": self.provider.name, "model": self.pcfg.model, "schema": "text", "masked": total_masked})
        return out


def get_ai_gateway(
    cfg: Any = None,
    profile: Optional[dict[str, Any]] = None,
    gemini_client: Any = None,
    mock_payload: Optional[dict[str, Any]] = None,
) -> AIGateway:
    pcfg = AIProviderConfig.resolve(cfg=cfg, profile=profile)
    if pcfg.provider == "mock":
        return AIGateway(MockProvider(canned_json=mock_payload), pcfg)
    if pcfg.provider in ("openai", "openai_compatible", "openrouter", "deepseek", "ollama", "local"):
        return AIGateway(OpenAICompatibleProvider(pcfg), pcfg)
    return AIGateway(GeminiProvider(pcfg, gemini_client=gemini_client), pcfg)


def get_gateway_status(cfg: Any = None) -> dict[str, Any]:
    pcfg = AIProviderConfig.resolve(cfg=cfg)
    return {
        "provider": pcfg.provider,
        "model": pcfg.model,
        "fallback_count": len(pcfg.fallback_models),
        "base_url_configured": bool(pcfg.base_url),
        "privacy_gate_class_a": pcfg.block_class_a_external,
        "privacy_mode": pcfg.privacy_mode,
    }
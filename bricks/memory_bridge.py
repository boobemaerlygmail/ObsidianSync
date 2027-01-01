from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    FullVaultIndex,
    atomic_write_text,
    load_config,
    log,
    redact_passwords_only,
    sanitize_secret,
    split_frontmatter,
)

ENV_PATH = BASE_DIR / ".env"
HANDOFF_DIR = BASE_DIR / "handoff"
SYNC_STATE_PATH = HANDOFF_DIR / "hindsight_sync_state.json"
LOCK_PATH = HANDOFF_DIR / ".memory_bridge.lock"

DEFAULT_HINDSIGHT_URL = "https://api.hindsight.vectorize.io"
DEFAULT_HINDSIGHT_BANK = "obsidian-personal"
DEFAULT_HONCHO_URL = "https://api.honcho.dev"
DEFAULT_HONCHO_WORKSPACE = "obsidian-personal"
DEFAULT_HONCHO_SESSION = "telegram-daily"

PRIVATE_STEM_RE = re.compile(
    r"(?:парол|аккаунт|харада|токен|ключ\w*\s+api|банк\w*\s+карт|логин|secret|password)",
    flags=re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"(?:\bAIza[0-9A-Za-z\-_]{25,}\b|\bsk-[0-9A-Za-z\-_]{20,}\b|\bAQ\.[0-9A-Za-z\-_]{20,}\b|\bhsk_[0-9A-Za-z_\-]{20,}\b|\bhch-[0-9A-Za-z_\-]{20,}\b|\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b)"
)
SECRET_KV_RE = re.compile(
    r"(?i)((?:api_key|api_token|bot_token|password|secret|passwd|token)\s*[:=]\s*['\"]?)([^'\"\s,;]{8,})"
)
HOUSE_GANTT_BLOCK_RE = re.compile(
    r"<!--\s*HOUSE_GANTT_START\s*-->[\s\S]*?<!--\s*HOUSE_GANTT_END\s*-->",
    flags=re.IGNORECASE,
)
SKIP_DIRS = {".obsidian", ".trash", ".git", "backups", "handoff", "__pycache__", "node_modules"}
MAX_NOTE_CHARS = 24_000


class _FileLock:
    def __init__(self, path: Path, wait_sec: float = 15.0):
        self.path, self.wait_sec, self._fd = path, wait_sec, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            import msvcrt
            dl = time.monotonic() + self.wait_sec
            while True:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= dl:
                        os.close(self._fd)
                        self._fd = None
                        raise RuntimeError(f"Процесс уже запущен ({self.path.name})") from exc
                    time.sleep(0.5)
        return self

    def __exit__(self, *_):
        if self._fd is not None:
            if os.name == "nt":
                import msvcrt
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(self._fd)
            self._fd = None


def load_env_map(env_path: Path = ENV_PATH) -> dict[str, str]:
    out = dict(os.environ)
    if env_path.exists():
        for ln in env_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            s = ln.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in out:
                out[k] = v
    return out


def mask_sensitive(text: str) -> str:
    txt = SECRET_RE.sub("bot***", text or "")
    txt = SECRET_KV_RE.sub(
        lambda m: m.group(0) if m.group(2).startswith("bot***") else m.group(1) + "bot***",
        txt,
    )
    return redact_passwords_only(txt)


def clean_note_for_memory(raw_text: str) -> str:
    cleaned = HOUSE_GANTT_BLOCK_RE.sub("", raw_text or "")
    return mask_sensitive(cleaned).strip()


def is_private_note(path: Path, raw_text: str = "") -> bool:
    if PRIVATE_STEM_RE.search(path.stem):
        return True
    fm, _ = split_frontmatter(raw_text)
    if fm and re.search(r"(?i)\b(?:private|secret|password|не\s+синхронизировать)\b", fm):
        return True
    return False


def _load_sync_state() -> dict:
    if not SYNC_STATE_PATH.exists():
        return {"bank_id": "", "hashes": {}}
    try:
        data = json.loads(SYNC_STATE_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("hashes"), dict):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"bank_id": "", "hashes": {}}


def _save_sync_state(data: dict) -> None:
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(SYNC_STATE_PATH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _safe_close(client) -> None:
    if client is None:
        return
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _create_hindsight_client(env: dict[str, str]):
    from hindsight_client import Hindsight
    base_url = (env.get("HINDSIGHT_API_URL") or env.get("HINDSIGHT_BASE_URL") or DEFAULT_HINDSIGHT_URL).strip()
    api_key = (env.get("HINDSIGHT_API_KEY") or "").strip()
    if "localhost" not in base_url and "127.0.0.1" not in base_url and not api_key:
        raise RuntimeError("Для Hindsight Cloud задайте HINDSIGHT_API_KEY в C:\\ObsidianSync\\.env.")
    sig = inspect.signature(Hindsight.__init__)
    kwargs = {"base_url": base_url}
    if api_key and "api_key" in sig.parameters:
        kwargs["api_key"] = api_key
    return Hindsight(**kwargs), (env.get("HINDSIGHT_BANK_ID") or DEFAULT_HINDSIGHT_BANK).strip()


def _create_honcho_client(env: dict[str, str]):
    from honcho import Honcho
    base_url = (env.get("HONCHO_BASE_URL") or env.get("HONCHO_URL") or "").strip()
    api_key = (env.get("HONCHO_API_KEY") or "").strip()
    ws_id = (env.get("HONCHO_WORKSPACE_ID") or DEFAULT_HONCHO_WORKSPACE).strip()
    is_local = bool(base_url and ("localhost" in base_url or "127.0.0.1" in base_url))
    if not is_local and not api_key:
        raise RuntimeError("Для Honcho Cloud задайте HONCHO_API_KEY в C:\\ObsidianSync\\.env.")
    sig = inspect.signature(Honcho.__init__)
    kwargs: dict = {}
    if "workspace_id" in sig.parameters:
        kwargs["workspace_id"] = ws_id
    if api_key and "api_key" in sig.parameters:
        kwargs["api_key"] = api_key
    if base_url and "base_url" in sig.parameters:
        kwargs["base_url"] = base_url
    return Honcho(**kwargs), ws_id


def collect_notes_for_sync(vault_root: Path, filters: list[str], limit: int) -> list[tuple[Path, str, str]]:
    filter_lows = [f.strip().lower().replace("\\", "/") for f in filters if f.strip()]
    out: list[tuple[Path, str, str]] = []
    for md in sorted(vault_root.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            rel = str(md.relative_to(vault_root)).replace("\\", "/")
        except ValueError:
            continue
        parts_low = [x.lower() for x in Path(rel).parts[:-1]]
        if any(x in SKIP_DIRS or x.startswith(".") for x in parts_low):
            continue
        rel_low = rel.lower()
        if filter_lows and not any(fl in rel_low for fl in filter_lows):
            continue
        try:
            raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        if is_private_note(md, raw):
            continue
        safe_body = clean_note_for_memory(raw)
        if len(safe_body) < 20:
            continue
        if len(safe_body) > MAX_NOTE_CHARS:
            safe_body = safe_body[:MAX_NOTE_CHARS] + "\n...(обрезано по лимиту)"
        sha = hashlib.sha256(safe_body.encode("utf-8")).hexdigest()[:16]
        out.append((md, rel, sha))
        if len(out) >= limit:
            break
    return out


def sync_to_hindsight(filters: list[str], limit: int, apply: bool) -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        env = load_env_map()
        state = _load_sync_state()
        hashes: dict[str, str] = state["hashes"]

        candidates = collect_notes_for_sync(cfg.vault_root, filters, limit)
        to_send: list[tuple[Path, str, str]] = []
        skipped = 0
        for md, rel, sha in candidates:
            if hashes.get(rel) == sha:
                skipped += 1
            else:
                to_send.append((md, rel, sha))

        print(f"=== СИНХРОНИЗАЦИЯ OBSIDIAN -> HINDSIGHT ({'ПРИМЕНЕНИЕ' if apply else 'ПРОСМОТР DRY-RUN'}) ===", flush=True)
        print(f"  – фильтры: {', '.join(filters) if filters else 'весь Vault'} | лимит: {limit}", flush=True)
        print(f"  – отобрано заметок: {len(candidates)} | без изменений (кэш): {skipped} | к отправке: {len(to_send)}", flush=True)
        for _, rel, sha in to_send[:25]:
            print(f"    – {rel} (sha:{sha})", flush=True)

        if not apply or not to_send:
            if not apply and to_send:
                print("  – подсказка: добавьте флаг --apply для отправки в Hindsight.", flush=True)
            return

        client, bank_id = _create_hindsight_client(env)
        sent = 0
        try:
            for md, rel, sha in to_send:
                raw = md.read_text(encoding="utf-8-sig", errors="ignore")
                safe_body = clean_note_for_memory(raw)[:MAX_NOTE_CHARS]
                payload = f"Источник (Obsidian): {rel}\nДата файла: {datetime.fromtimestamp(md.stat().st_mtime).strftime('%d.%m.%Y %H:%M')}\n\n{safe_body}"
                client.retain(bank_id=bank_id, content=payload)
                hashes[rel] = sha
                sent += 1
                print(f"  [OK {sent}/{len(to_send)}] загружено в банк '{bank_id}': {rel}", flush=True)
        finally:
            _safe_close(client)

        state["bank_id"] = bank_id
        state["updated_at"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        _save_sync_state(state)
        print(f"[HINDSIGHT] Синхронизация завершена: отправлено {sent} заметок.", flush=True)


def log_turn_to_honcho(user_text: str, assistant_text: str, session_id: str = DEFAULT_HONCHO_SESSION) -> bool:
    env = load_env_map()
    honcho = None
    try:
        honcho, ws_id = _create_honcho_client(env)
        u_peer = honcho.peer("owner")
        a_peer = honcho.peer("assistant")
        sess = honcho.session(session_id)
        msgs = []
        if user_text.strip():
            msgs.append(u_peer.message(mask_sensitive(user_text.strip())))
        if assistant_text.strip():
            msgs.append(a_peer.message(mask_sensitive(assistant_text.strip())))
        if not msgs:
            return False
        sess.add_messages(msgs)
        log.info("[HONCHO] Записано сообщений: %d (workspace=%s, session=%s)", len(msgs), ws_id, session_id)
        return True
    finally:
        _safe_close(honcho)


def format_recall_results(res, max_items: int = 8) -> list[str]:
    items = getattr(res, "results", None)
    if items is None and isinstance(res, dict):
        items = res.get("results")
    if not items:
        return [str(res)[:1000]] if res else []
    lines: list[str] = []
    for it in list(items)[:max_items]:
        txt = getattr(it, "text", None) or (it.get("text") if isinstance(it, dict) else str(it))
        tp = getattr(it, "type", None) or (it.get("type") if isinstance(it, dict) else "")
        clean = re.sub(r"\s+", " ", str(txt or "")).strip()
        if clean:
            lines.append(f"– [{tp or 'fact'}] {clean[:280]}")
    return lines


def get_dual_memory_context(question: str, session_id: str = DEFAULT_HONCHO_SESSION, max_facts: int = 8) -> dict[str, str]:
    env = load_env_map()
    hs_lines: list[str] = []
    ho_parts: list[str] = []

    hs = None
    try:
        hs, bank_id = _create_hindsight_client(env)
        res = hs.recall(bank_id=bank_id, query=question)
        hs_lines = format_recall_results(res, max_items=max_facts)
    except Exception as exc:
        hs_lines = [f"[Hindsight недоступен: {sanitize_secret(str(exc))}]"]
    finally:
        _safe_close(hs)

    ho = None
    try:
        ho, _ = _create_honcho_client(env)
        sess = ho.session(session_id)
        if hasattr(sess, "context"):
            try:
                ctx = None
                for kw in (
                    {"peer_target": "owner", "search_query": question},
                    {"peer_target": "owner"},
                    {},
                ):
                    try:
                        ctx = sess.context(**kw)
                        break
                    except Exception:
                        continue
                if ctx:
                    summary_txt = getattr(ctx, "summary", None) or getattr(ctx, "representation", None)
                    msgs_list = getattr(ctx, "messages", None) or []
                    ctx_lines = []
                    if summary_txt:
                        ctx_lines.append(str(summary_txt)[:600])
                    for m in list(msgs_list)[-6:]:
                        c_txt = getattr(m, "content", None) or str(m)
                        p_id = getattr(m, "peer_id", None) or "msg"
                        ctx_lines.append(f"– [{p_id}] {str(c_txt)[:220]}")
                    ho_parts.append("Свежий контекст сессии:\n" + ("\n".join(ctx_lines) if ctx_lines else str(ctx)[:900]))
            except Exception as exc_ctx:
                ho_parts.append(f"[Контекст сессии пропущен: {sanitize_secret(str(exc_ctx))}]")
        try:
            owner = ho.peer("owner")
            ans = owner.chat(question)
            if ans:
                ho_parts.append("Выводы Honcho:\n" + str(ans)[:1200])
        except Exception as exc_chat:
            ho_parts.append(f"[Honcho chat недоступен: {sanitize_secret(str(exc_chat))}]")
    except Exception as exc:
        ho_parts.append(f"[Honcho недоступен: {sanitize_secret(str(exc))}]")
    finally:
        _safe_close(ho)

    return {
        "hindsight": "\n".join(hs_lines),
        "honcho": "\n\n".join(ho_parts),
    }


def query_dual_memory(question: str, session_id: str = DEFAULT_HONCHO_SESSION) -> None:
    print(f"=== ДВОЙНОЙ ЗАПРОС ПАМЯТИ: {question} ===", flush=True)
    ctx = get_dual_memory_context(question, session_id=session_id)
    print("\n--- 1. HINDSIGHT (факты из Obsidian) ---", flush=True)
    print(ctx["hindsight"] or "– фактов не найдено", flush=True)
    print("\n--- 2. HONCHO (сессия + поведенческие выводы) ---", flush=True)
    print(ctx["honcho"] or "– выводов пока нет", flush=True)


def run_selftest() -> None:
    assert is_private_note(Path("Пароли.md"), "текст") is True
    assert is_private_note(Path("Мой дом.md"), "---\ntags: [private]\n---\nсекрет") is True
    assert is_private_note(Path("Мой дом.md"), "---\ntags: [house]\n---\nсруб") is False
    raw_with_gantt = "Реальная заметка\n<!-- HOUSE_GANTT_START -->\nСтарый шум 1 из 34\n<!-- HOUSE_GANTT_END -->\nПосле"
    cleaned = clean_note_for_memory(raw_with_gantt)
    assert "Старый шум" not in cleaned and "Реальная заметка" in cleaned and "После" in cleaned
    masked = mask_sensitive("ключи hsk_1234567890123456789012345 и hch-v3-1234567890123456789012345")
    assert "hsk_12345" not in masked and "hch-v3-12345" not in masked
    print("[SELFTEST memory_bridge v2] PASS (очистка старого Ганта, маскирование hsk_/hch-, приватность OK).", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Мост Obsidian (SSOT) + Hindsight (факты) + Honcho (диалоги) v2")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--sync-hindsight", action="store_true")
    ap.add_argument("--folders", default="Мой дом,Право,Требуется сделать в машине,Савчука,Архитектор")
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--log-turn", action="store_true")
    ap.add_argument("--user", default="")
    ap.add_argument("--assistant", default="")
    ap.add_argument("--session", default=DEFAULT_HONCHO_SESSION)
    ap.add_argument("--query", default="")
    args = ap.parse_args()

    if args.selftest:
        run_selftest()
        return
    if args.sync_hindsight:
        fl = [x.strip() for x in args.folders.split(",") if x.strip()]
        sync_to_hindsight(fl, limit=max(1, args.limit), apply=args.apply)
        return
    if args.log_turn:
        ok = log_turn_to_honcho(args.user, args.assistant, args.session)
        print(f"[HONCHO] Статус записи: {'OK' if ok else 'пропущено'}", flush=True)
        return
    if args.query:
        query_dual_memory(args.query, session_id=args.session)
        return
    run_selftest()


if __name__ == "__main__":
    main()
from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


SCRIPT_DIR = Path(__file__).resolve().parent

EXCLUDED_DIRS = {
    "backups",
    "__pycache__",
    ".venv",
    "venv",
    ".git",
    "logs",
    "archive",
    "handoff",
    ".obsidian",
    ".mypy_cache",
    ".pytest_cache",
    "node_modules",
}

EXCLUDED_FILE_PATTERNS = (
    re.compile(r"^\.env($|\.)", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"credential", re.IGNORECASE),
    re.compile(r"token", re.IGNORECASE),
    re.compile(r"private", re.IGNORECASE),
    re.compile(r"backup", re.IGNORECASE),
    re.compile(r"\.(pem|key|pfx|p12|sqlite|db|pyc|pyo|exe|dll|zip|7z|rar|png|jpg|jpeg|mp3|ogg|wav)$", re.IGNORECASE),
)

DEFAULT_EXTENSIONS = {".py", ".md", ".json", ".yaml", ".yml", ".toml", ".ini"}
SKIPPED_FILENAMES = {"CODE_SNAPSHOT.md", "HANDOFF_FACTS.md", "HANDOFF.md", "state.json"}

SECRET_REGEXES = (
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,55}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,45}\b"),
    re.compile(r"\bAQ\.[A-Za-z0-9_-]{20,100}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,100}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,60}\b"),
)

ASSIGNMENT_SECRET_RE = re.compile(
    r"""(?ix)
    (\b(?:bot_token|telegram_token|tg_token|api_key|gemini_api_key|openai_api_key|
        password|passwd|secret_key|access_token|refresh_token|seed_phrase|mnemonic)\b
    \s*[:=]\s*["'])
    ([^"'\r\n]{6,})
    (["'])
    """
)

SUSPICIOUS_CODE_CHARS = {
    "\u2192": "U+2192 стрелка вместо ASCII '->'",
    "\u2190": "U+2190 стрелка",
    "\u2014": "U+2014 длинное тире в коде",
    "\u200b": "U+200B невидимый пробел нулевой ширины",
    "\u200c": "U+200C невидимый разделитель",
    "\u200d": "U+200D невидимый соединитель",
    "\ufeff": "U+FEFF внутренний символ BOM",
}

LANG_BY_EXT = {
    ".py": "python",
    ".md": "markdown",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
}


def configure_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


class SingleInstanceLock:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self) -> "SingleInstanceLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RuntimeError(
                f"обнаружен активный экземпляр скрипта (файл блокировки: {self.lock_path})"
            ) from exc
        self._fd = fd
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fd is None:
            return
        try:
            if os.name == "nt":
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = None


def atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def backup_with_rotation(target: Path, backup_dir: Path, keep: int = 10) -> Path | None:
    if not target.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%d%m%Y_%H%M%S")
    backup_path = backup_dir / f"{target.name}.{stamp}.bak"
    seq = 1
    while backup_path.exists():
        backup_path = backup_dir / f"{target.name}.{stamp}_{seq}.bak"
        seq += 1

    raw_bytes = target.read_bytes()
    tmp_bak = backup_dir / f".{backup_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with tmp_bak.open("wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        tmp_bak.replace(backup_path)
    finally:
        if tmp_bak.exists():
            try:
                tmp_bak.unlink()
            except OSError:
                pass

    existing = sorted(
        backup_dir.glob(f"{target.name}.*.bak"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_file in existing[keep:]:
        try:
            old_file.unlink()
        except OSError:
            pass
    return backup_path


def read_text_utf8_sig(path: Path) -> tuple[str | None, str | None]:
    try:
        return path.read_text(encoding="utf-8-sig"), None
    except UnicodeDecodeError as exc:
        return None, f"ошибка кодировки UTF-8: {exc}"
    except OSError as exc:
        return None, f"ошибка чтения файла: {exc}"


def load_state(state_path: Path, backup_dir: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "schema_version": 1,
        "last_run_date": "",
        "last_run_time": "",
        "last_snapshot_sha256": "",
        "runs_count": 0,
    }
    if not state_path.exists():
        return default_state
    raw, err = read_text_utf8_sig(state_path)
    if err is not None or raw is None or not raw.strip():
        backup_with_rotation(state_path, backup_dir)
        return default_state
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            backup_with_rotation(state_path, backup_dir)
            return default_state
        merged = dict(default_state)
        merged.update(parsed)
        return merged
    except json.JSONDecodeError:
        backup_with_rotation(state_path, backup_dir)
        return default_state


def make_fence(text: str) -> str:
    runs = re.findall(r"`+", text)
    max_run = max((len(r) for r in runs), default=0)
    return "`" * max(3, max_run + 1)


def sanitize_secrets(text: str) -> tuple[str, int]:
    total_hits = 0
    cleaned = text
    for pattern in SECRET_REGEXES:
        cleaned, count = pattern.subn("bot***", cleaned)
        total_hits += count

    def _replace_assign(match: re.Match[str]) -> str:
        nonlocal total_hits
        val = match.group(2).strip()
        if val in {"bot***", "YOUR_TOKEN", "CHANGE_ME", "placeholder"}:
            return match.group(0)
        total_hits += 1
        return f"{match.group(1)}bot***{match.group(3)}"

    cleaned = ASSIGNMENT_SECRET_RE.sub(_replace_assign, cleaned)
    return cleaned, total_hits


def estimate_tokens(text: str) -> int:
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    return math.ceil((ascii_chars / 3.5) + (non_ascii_chars / 1.8))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_excluded_path(path: Path, root: Path) -> bool:
    # EXCLUDE_RUNTIME_SCHEDULE_V81
    if str(path).replace("\\", "/").rsplit("/", 1)[-1].lower() == "schedule.json":
        return True
    rel_parts = path.relative_to(root).parts
    for part in rel_parts[:-1]:
        if part in EXCLUDED_DIRS:
            return True
    name = path.name
    if name in SKIPPED_FILENAMES or name.startswith("."):
        return True
    for pat in EXCLUDED_FILE_PATTERNS:
        if pat.search(name):
            return True
    return False


def audit_python_source(source: str, rel_path: str) -> dict[str, Any]:
    symbols: list[str] = []
    syntax_error: str | None = None
    char_warnings: list[str] = []

    for line_no, line in enumerate(source.splitlines(), start=1):
        for bad_ch, desc in SUSPICIOUS_CODE_CHARS.items():
            if bad_ch in line:
                char_warnings.append(f"строка {line_no} ({desc})")

    try:
        tree = ast.parse(source, filename=rel_path)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                methods = [
                    item.name
                    for item in node.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                suffix = f" ({', '.join(methods)})" if methods else ""
                symbols.append(f"class {node.name}{suffix}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(f"def {node.name}()")
    except SyntaxError as exc:
        syntax_error = f"строка {exc.lineno}: {exc.msg}"

    return {
        "symbols": symbols,
        "syntax_error": syntax_error,
        "char_warnings": char_warnings,
    }


def collect_project_files(root: Path, extensions: set[str]) -> list[Path]:
    found: list[Path] = []
    if not root.exists():
        return found
    for item in root.rglob("*"):
        if not item.is_file():
            continue
        if item.suffix.lower() not in extensions:
            continue
        if is_excluded_path(item, root):
            continue
        if item.resolve() == Path(__file__).resolve():
            continue
        found.append(item)
    found.sort(key=lambda p: str(p.relative_to(root)).lower())
    return found


def build_handoff_template(today_str: str, project_name: str, root: Path) -> str:
    return "\n".join(
        [
            "---",
            "type: project-handoff",
            f"project: {project_name}",
            f"date: {today_str}",
            "status: active",
            "tags:",
            "  - handoff",
            "  - architecture",
            "---",
            "",
            f"# Паспорт состояния проекта {project_name}",
            "",
            "## Цель и актуальная версия",
            f"– путь проекта: {root}",
            "– версия системы: заполнить из последнего подтвержденного шага",
            "",
            "## Журнал архитектурных решений и динамика (ADR)",
            "– решение: заполнить ключевые принятые решения и отвергнутые варианты",
            "",
            "## Неизменяемые инварианты",
            "– кодировка чтения utf-8-sig, записи utf-8, даты формата дд.мм.гггг, бэкапы и атомарная запись.",
            "",
            "## Подтвержденный статус и известные дефекты",
            "– пройденные проверки: указать результаты --selftest",
            "– открытые дефекты: перечислить",
            "",
            "## Точка продолжения (Next Step)",
            "– следующий шаг: указать конкретное действие для нового чата",
            "",
        ]
    )


def build_pack(
    root: Path,
    extensions: set[str],
    max_file_bytes: int,
    max_total_tokens_est: int,
    backup_keep: int,
) -> int:
    handoff_dir = root / "handoff"
    archive_dir = root / "archive"
    backup_dir = root / "backups" / "handoff"
    lock_path = handoff_dir / ".make_handoff_pack.lock"
    state_path = handoff_dir / "state.json"

    handoff_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    now = dt.datetime.now()
    today_str = now.strftime("%d.%m.%Y")
    time_str = now.strftime("%H:%M:%S")
    project_name = root.name or "Project"

    with SingleInstanceLock(lock_path):
        state = load_state(state_path, backup_dir)
        files = collect_project_files(root, extensions)

        snapshot_chunks: list[str] = [
            "---",
            "type: code-snapshot",
            f"project: {project_name}",
            f"date: {today_str}",
            f"time: {time_str}",
            f"files_count: {len(files)}",
            "---",
            "",
            f"# Актуальный слепок кода ({today_str} {time_str})",
            "",
        ]

        facts_lines: list[str] = [
            "---",
            "type: handoff-facts",
            f"project: {project_name}",
            f"date: {today_str}",
            f"time: {time_str}",
            "---",
            "",
            f"# Детерминированный манифест фактов ({today_str} {time_str})",
            "",
            "## Сводка среды",
            f"– корневая директория: {root}",
            f"– версия Python: {sys.version.split()[0]}",
            f"– найдено файлов по фильтру: {len(files)}",
            "",
            "## Реестр файлов и статический аудит",
        ]

        total_redactions = 0
        total_syntax_errors = 0
        total_char_warnings = 0
        truncated_files: list[str] = []
        skipped_errors: list[str] = []
        running_tokens = estimate_tokens("\n".join(snapshot_chunks))
        stop_loss_triggered = False

        if not files:
            facts_lines.append("– файлы проекта не обнаружены (холодный старт).")
            snapshot_chunks.append("– файлы проекта по заданным расширениям отсутствуют.")

        for file_path in files:
            rel = str(file_path.relative_to(root)).replace("\\", "/")
            size_bytes = file_path.stat().st_size
            raw_text, read_err = read_text_utf8_sig(file_path)

            if read_err is not None or raw_text is None:
                skipped_errors.append(f"{rel} - {read_err}")
                facts_lines.append(f"– файл {rel}: ошибка чтения ({read_err})")
                continue

            sanitized, redactions = sanitize_secrets(raw_text)
            total_redactions += redactions
            digest = sha256_text(sanitized)[:16]
            file_tokens = estimate_tokens(sanitized)

            audit_info: dict[str, Any] | None = None
            if file_path.suffix.lower() == ".py":
                audit_info = audit_python_source(sanitized, rel)
                if audit_info["syntax_error"]:
                    total_syntax_errors += 1
                total_char_warnings += len(audit_info["char_warnings"])

            facts_lines.append(f"– файл: {rel}")
            facts_lines.append(f"  – размер байт: {size_bytes}")
            facts_lines.append(f"  – консервативная оценка токенов: {file_tokens}")
            facts_lines.append(f"  – sha256 (16): {digest}")
            facts_lines.append(f"  – замаскировано секретов (bot***): {redactions}")
            if audit_info is not None:
                sym_str = ", ".join(audit_info["symbols"]) if audit_info["symbols"] else "нет верхнеуровневых объявлений"
                facts_lines.append(f"  – символы AST: {sym_str}")
                if audit_info["syntax_error"]:
                    facts_lines.append(f"  – ОШИБКА СИНТАКСИСА: {audit_info['syntax_error']}")
                if audit_info["char_warnings"]:
                    facts_lines.append(
                        f"  – ПРЕДУПРЕЖДЕНИЕ СИМВОЛОВ: {'; '.join(audit_info['char_warnings'])}"
                    )

            include_full = True
            omission_reason = ""
            if size_bytes > max_file_bytes:
                include_full = False
                omission_reason = f"превышен лимит файла ({size_bytes} > {max_file_bytes} байт)"
            elif running_tokens + file_tokens > max_total_tokens_est:
                include_full = False
                stop_loss_triggered = True
                omission_reason = (
                    f"сработал Stop-Loss общего бюджета токенов "
                    f"(текущая оценка {running_tokens} + {file_tokens} > {max_total_tokens_est})"
                )

            if include_full:
                fence = make_fence(sanitized)
                lang = LANG_BY_EXT.get(file_path.suffix.lower(), "")
                block = "\n".join(
                    [
                        f"## Файл: {rel}",
                        f"– sha256: {digest}",
                        f"{fence}{lang}",
                        sanitized.rstrip("\r\n"),
                        fence,
                        "",
                    ]
                )
                snapshot_chunks.append(block)
                running_tokens += estimate_tokens(block)
            else:
                truncated_files.append(f"{rel} ({omission_reason})")
                summary_block = [
                    f"## Файл (свернут по Stop-Loss): {rel}",
                    f"– причина: {omission_reason}",
                    f"– sha256: {digest}",
                ]
                if audit_info is not None and audit_info["symbols"]:
                    summary_block.append(f"– символы AST: {', '.join(audit_info['symbols'])}")
                summary_block.append("")
                block_text = "\n".join(summary_block)
                snapshot_chunks.append(block_text)
                running_tokens += estimate_tokens(block_text)

        facts_lines.extend(
            [
                "",
                "## Итоговый контроль качества и Stop-Loss",
                f"– суммарная консервативная оценка токенов CODE_SNAPSHOT.md: {running_tokens}",
                f"– лимит Stop-Loss по токенам: {max_total_tokens_est}",
                f"– статус Stop-Loss: {'АКТИВИРОВАН' if stop_loss_triggered else 'норма'}",
                f"– всего замаскировано секретов (bot***): {total_redactions}",
                f"– синтаксических ошибок Python: {total_syntax_errors}",
                f"– предупреждений по запрещенным символам: {total_char_warnings}",
                f"– свернутых файлов: {len(truncated_files)}",
                f"– файлов с ошибками чтения: {len(skipped_errors)}",
            ]
        )
        if truncated_files:
            facts_lines.append("– перечень свернутых файлов:")
            for item in truncated_files:
                facts_lines.append(f"  – {item}")

        snapshot_text = "\n".join(snapshot_chunks).rstrip() + "\n"
        facts_text = "\n".join(facts_lines).rstrip() + "\n"

        snapshot_path = handoff_dir / "CODE_SNAPSHOT.md"
        facts_path = handoff_dir / "HANDOFF_FACTS.md"
        handoff_path = handoff_dir / "HANDOFF.md"

        backup_with_rotation(snapshot_path, backup_dir, keep=backup_keep)
        backup_with_rotation(facts_path, backup_dir, keep=backup_keep)
        atomic_write_text(snapshot_path, snapshot_text)
        atomic_write_text(facts_path, facts_text)

        if not handoff_path.exists():
            atomic_write_text(handoff_path, build_handoff_template(today_str, project_name, root))

        state["last_run_date"] = today_str
        state["last_run_time"] = time_str
        state["last_snapshot_sha256"] = sha256_text(snapshot_text)
        state["last_estimated_tokens"] = running_tokens
        state["runs_count"] = int(state.get("runs_count", 0)) + 1
        backup_with_rotation(state_path, backup_dir, keep=backup_keep)
        atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

        print(f"[OK] Пакет переноса собран: {handoff_dir}")
        print(f"– файлов обработано: {len(files)}")
        print(f"– консервативная оценка токенов CODE_SNAPSHOT.md: {running_tokens} (лимит {max_total_tokens_est})")
        print(f"– замаскировано секретов (bot***): {total_redactions}")
        print(f"– синтаксических ошибок Python: {total_syntax_errors}")
        print(f"– предупреждений по символам (например U+2192): {total_char_warnings}")
        if stop_loss_triggered:
            print("[STOP-LOSS] Часть файлов свернута до сигнатур - проверьте HANDOFF_FACTS.md")
            return 3
        if total_syntax_errors > 0 or total_char_warnings > 0:
            print("[ВНИМАНИЕ] Обнаружены дефекты кода - откройте HANDOFF_FACTS.md перед переносом")
            return 4
        return 0


def search_archive(root: Path, query: str, context_lines: int = 3, max_hits: int = 20) -> int:
    archive_dir = root / "archive"
    if not archive_dir.exists():
        print(f"[INFO] Папка архива не найдена: {archive_dir}")
        return 1
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    hits = 0
    for file_path in sorted(archive_dir.rglob("*")):
        if not file_path.is_file() or file_path.suffix.lower() not in {".md", ".txt"}:
            continue
        text, err = read_text_utf8_sig(file_path)
        if err is not None or text is None:
            print(f"[WARN] Пропуск {file_path.name}: {err}")
            continue
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if pattern.search(line):
                hits += 1
                start = max(0, idx - context_lines)
                end = min(len(lines), idx + context_lines + 1)
                print(f"\n--- Совпадение {hits} | {file_path.name} | строка {idx + 1} ---")
                for pos in range(start, end):
                    marker = ">" if pos == idx else " "
                    clean_line, _ = sanitize_secrets(lines[pos])
                    print(f"{marker} {pos + 1}: {clean_line}")
                if hits >= max_hits:
                    print(f"\n[STOP] Достигнут лимит вывода ({max_hits} совпадений).")
                    return 0
    if hits == 0:
        print(f"[INFO] По запросу '{query}' совпадений в {archive_dir} не найдено.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Сборка отказоустойчивого пакета переноса контекста и поиск по холодному архиву."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=SCRIPT_DIR,
        help="Корневая директория проекта (по умолчанию директория скрипта).",
    )
    parser.add_argument(
        "--ext",
        type=str,
        default=".py,.md,.json,.yaml,.yml,.toml",
        help="Список расширений через запятую.",
    )
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=150000,
        help="Лимит размера одного файла в байтах для полного включения.",
    )
    parser.add_argument(
        "--max-tokens-est",
        type=int,
        default=80000,
        help="Порог Stop-Loss по консервативной оценке токенов CODE_SNAPSHOT.md.",
    )
    parser.add_argument(
        "--backup-keep",
        type=int,
        default=10,
        help="Количество хранимых резервных копий на файл.",
    )
    parser.add_argument(
        "--search-archive",
        type=str,
        default="",
        help="Точечный поиск по папке archive/ без пересборки пакета.",
    )
    return parser.parse_args()


def main() -> int:
    configure_console()
    args = parse_args()
    root = args.root.resolve()
    if args.search_archive.strip():
        return search_archive(root=root, query=args.search_archive.strip())

    extensions = {
        ext.strip().lower() if ext.strip().startswith(".") else f".{ext.strip().lower()}"
        for ext in args.ext.split(",")
        if ext.strip()
    }
    if not extensions:
        extensions = set(DEFAULT_EXTENSIONS)

    try:
        return build_pack(
            root=root,
            extensions=extensions,
            max_file_bytes=max(1024, args.max_file_bytes),
            max_total_tokens_est=max(2000, args.max_tokens_est),
            backup_keep=max(1, args.backup_keep),
        )
    except RuntimeError as exc:
        print(f"[LOCK] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

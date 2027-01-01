from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import (
    FENCE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    norm_dedup_key,
)

LOCK_PATH = BASE_DIR / "handoff" / ".task_dedup_guard.lock"
WIKILINK_PLAIN_RE = re.compile(r"\[\[(?:[^\]|]+\|)?([^\]]+)\]\]")
DATE_LINK_RE = re.compile(r"\[\[(\d{2}\.\d{2}\.\d{4})(?:\|[^\]]+)?\]\]")
TAIL_META_RE = re.compile(r"\s*\*\((?:из|причина|последние действия)[^)]*\)\*", flags=re.IGNORECASE)
TASK_LIKE_RE = re.compile(r"^([ \t]*)(?:[-*–•]|\d+\.)\s+(?:\[[ xX/\-]\]|⏸\ufe0f?|🟥)")

RESOLVED_PATTERNS = (
    re.compile(r"внимательно\s+прочитать\s+должностные\s+инструкц", flags=re.IGNORECASE),
    re.compile(r"закрыть\s+долг\s+по\s+должностным\s+инструкц", flags=re.IGNORECASE),
    re.compile(r"незавершенные\s+должностные\s+инструкц", flags=re.IGNORECASE),
    re.compile(r"доработать\s+и\s+сдать\s+должностные\s+инструкц", flags=re.IGNORECASE),
)


class _FileLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                os.close(self._fd)
                self._fd = None
                raise RuntimeError(f"Процесс уже запущен ({self.lock_path.name})") from exc
        return self

    def __exit__(self, exc_type, exc, tb):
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


def _indent_len(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _canonical_task_key(line: str) -> str:
    s = TAIL_META_RE.sub("", line)
    s = re.sub(r"^\s*(?:[-*–•]|\d+\.)\s*(?:\[[ xX/\-]\]\s*)?(?:⏸\ufe0f?|🟥|✅)?\s*", "", s)
    return norm_dedup_key(s)


def _clean_task_file(path: Path, apply: bool) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = raw.splitlines()
    out: list[str] = []
    seen_keys: set[str] = set()
    removed_resolved = 0
    removed_dups = 0
    in_fence = False
    skip_children_indent: int | None = None

    for ln in lines:
        if ln.lstrip().startswith(FENCE):
            in_fence = not in_fence
            skip_children_indent = None
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue

        if skip_children_indent is not None:
            if ln.strip() and _indent_len(ln) > skip_children_indent:
                continue
            skip_children_indent = None

        tm = TASK_LIKE_RE.match(ln)
        if tm:
            cur_ind = _indent_len(ln)
            plain_ln = WIKILINK_PLAIN_RE.sub(r"\1", ln)
            if any(rx.search(plain_ln) for rx in RESOLVED_PATTERNS):
                removed_resolved += 1
                skip_children_indent = cur_ind
                continue

            if cur_ind == 0:
                ck = _canonical_task_key(ln)
                if ck and ck in seen_keys:
                    removed_dups += 1
                    skip_children_indent = cur_ind
                    continue
                if ck:
                    seen_keys.add(ck)

        out.append(ln)

    if apply and (removed_resolved > 0 or removed_dups > 0):
        backup_file(path, tag="dedup_guard")
        atomic_write_text(path, "\n".join(out).rstrip() + "\n")
    return removed_resolved, removed_dups


def _unlink_resolved_in_archive(path: Path, apply: bool) -> int:
    if not path.exists():
        return 0
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = raw.splitlines()
    out: list[str] = []
    unlinked = 0
    in_fence = False

    for ln in lines:
        if ln.lstrip().startswith(FENCE):
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            out.append(ln)
            continue

        plain_ln = WIKILINK_PLAIN_RE.sub(r"\1", ln)
        if any(rx.search(plain_ln) for rx in RESOLVED_PATTERNS) and DATE_LINK_RE.search(ln):
            new_ln = DATE_LINK_RE.sub(r"\1", ln)
            if new_ln != ln:
                unlinked += 1
                out.append(new_ln)
                continue
        out.append(ln)

    if apply and unlinked > 0:
        backup_file(path, tag="unlink_resolved")
        atomic_write_text(path, "\n".join(out).rstrip() + "\n")
    return unlinked


def run_cleanup(apply: bool = False) -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)

        task_targets: list[Path] = []
        seen: set[Path] = set()

        def add_t(p: Path | None) -> None:
            if p and p.exists():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    task_targets.append(p)

        add_t(vindex.find_note("Контроль и отложенные задачи"))
        for md in sorted(cfg.daily_dir.glob("*.md")):
            add_t(md)

        total_res = 0
        total_dup = 0
        for p in task_targets:
            r_cnt, d_cnt = _clean_task_file(p, apply=apply)
            total_res += r_cnt
            total_dup += d_cnt
            if r_cnt or d_cnt:
                print(f"– {p.name}: убрано решенных инструкций -> {r_cnt}, дублей -> {d_cnt}", flush=True)

        total_unlinked = 0
        for _, md in vindex.regular_notes:
            if md.stem.lower().startswith("анализ неделя"):
                u_cnt = _unlink_resolved_in_archive(md, apply=apply)
                total_unlinked += u_cnt
                if u_cnt:
                    print(f"– {md.name}: снято вики-ссылок с закрытых инструкций -> {u_cnt}", flush=True)

        print(
            f"[DEDUP_GUARD] Режим: {'ПРИМЕНЕНИЕ' if apply else 'ПРОВЕРКА'} | "
            f"удалено из дневников/контроля: {total_res}, дублей: {total_dup}, разлинковано в архивах: {total_unlinked}",
            flush=True,
        )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Полная очистка дублей и закрытой задачи по инструкциям ПЗГО")
    parser.add_argument("--apply", action="store_true", help="Применить изменения к файлам Vault")
    args = parser.parse_args()
    run_cleanup(apply=args.apply)


if __name__ == "__main__":
    main()
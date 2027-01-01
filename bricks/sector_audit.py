from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.daily_writer import (
    SUMMARY_THEME_SPECS,
    THEME_WIKILINK_LABELS,
    reorganize_priority_tasks_in_note,
)
from lego_core import (
    FENCE,
    WIKILINK_RE,
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    norm_key,
)

LOCK_PATH = BASE_DIR / "handoff" / ".sector_audit.lock"
REPORT_PATH = BASE_DIR / "handoff" / "sector_audit_report.md"
TASK_PREFIX_RE = re.compile(
    r"^([ \t]*(?:[-*–•]\s+(?:\[[ xX/\-]\]\s+)?)?)(?:(?:⏸\ufe0f?|🟥|✅)\s*)?(\[\[[^\]|]+(?:\|[^\]]+)?\]\]|[А-Яа-яЁёA-Za-z0-9 ]{2,35}):\s+(.+)$"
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


def _normalize_declared_theme(raw_prefix: str) -> str | None:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), raw_prefix).strip()
    nk = norm_key(plain)
    if "пзго" in nk:
        return "ПЗГО"
    if "архитектор" in nk:
        return "Архитектор"
    if "машин" in nk or "авто" in nk:
        return "Машина"
    if nk == "дом" or "мой дом" in nk:
        return "Мой дом"
    if "финанс" in nk or "коммунальн" in nk:
        return "Финансы"
    if "прав" in nk or "суд" in nk:
        return "Право"
    if "тело" in nk or "здоров" in nk:
        return "Тело и режим"
    if "семь" in nk or "окружен" in nk:
        return "Окружение и семья"
    if "покупк" in nk or "приобретен" in nk:
        return "Покупки"
    return None


def _score_body(body_text: str) -> dict[str, int]:
    plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), body_text)
    scores: dict[str, int] = {}
    for name, rx in SUMMARY_THEME_SPECS:
        scores[name] = len(rx.findall(plain))
    return scores


def run_sector_audit(apply: bool = False) -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)

        targets: list[Path] = []
        seen: set[Path] = set()

        def add_t(p: Path | None) -> None:
            if p and p.exists():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    targets.append(p)

        add_t(vindex.find_note("Контроль и отложенные задачи"))
        today = date.today()
        for delta in range(-7, 8):
            d = today + timedelta(days=delta)
            add_t(cfg.daily_dir / f"{d.strftime(cfg.date_format)}.md")

        for _, md in vindex.regular_notes:
            if md.stem.lower().startswith("неделя с "):
                add_t(md)

        findings: list[str] = []
        fixed_count = 0

        for path in targets:
            raw = path.read_text(encoding="utf-8-sig", errors="ignore")
            lines = raw.splitlines()
            changed = False
            in_fence = False

            for idx, ln in enumerate(lines):
                if ln.lstrip().startswith(FENCE):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                m = TASK_PREFIX_RE.match(ln)
                if not m:
                    continue
                lead, raw_pref, body = m.group(1), m.group(2), m.group(3)
                declared = _normalize_declared_theme(raw_pref)
                if not declared:
                    continue

                scores = _score_body(body)
                best_theme, best_score = max(scores.items(), key=lambda x: x[1])
                decl_score = scores.get(declared, 0)

                if best_theme != declared and best_score >= 2 and decl_score == 0:
                    new_pref = vindex.reconcile_wikilinks(THEME_WIKILINK_LABELS.get(best_theme, best_theme))
                    findings.append(
                        f"– {path.name} (стр. {idx + 1}): префикс [{declared}] -> [{best_theme}] (совпадений: {best_score}) | {body[:110]}"
                    )
                    if apply:
                        lines[idx] = f"{lead}{new_pref}: {body}"
                        changed = True
                        fixed_count += 1

            if apply and changed:
                backup_file(path, tag="sector_audit")
                atomic_write_text(path, "\n".join(lines).rstrip() + "\n")
                if path.parent.resolve() == cfg.daily_dir.resolve():
                    reorganize_priority_tasks_in_note(path, vindex=vindex)

        now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
        report_lines = [
            f"# Отчет аудита соответствия задач секторам ({now_str})",
            f"– режим: {'ПРИМЕНЕНИЕ (--apply)' if apply else 'ПРОВЕРКА'}",
            f"– проверено файлов: {len(targets)}",
            f"– найдено несоответствий: {len(findings)} | исправлено: {fixed_count}",
            "",
        ]
        if findings:
            report_lines.extend(findings)
        else:
            report_lines.append("– несоответствий префиксов и содержания задач не обнаружено")

        report_md = "\n".join(report_lines) + "\n"
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(REPORT_PATH, report_md)
        print(report_md, flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Аудит и исправление соответствия задач секторам")
    parser.add_argument("--apply", action="store_true", help="Исправить ошибочные префиксы и перегруппировать задачи")
    args = parser.parse_args()
    run_sector_audit(apply=args.apply)


if __name__ == "__main__":
    main()
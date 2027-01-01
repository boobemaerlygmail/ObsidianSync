from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.entity_linker import EntityLinker
from bricks.prompt_loader import load_prompt_bundle
from lego_core import (
    FullVaultIndex,
    atomic_write_text,
    backup_file,
    load_config,
    split_frontmatter,
)

LOCK_PATH = BASE_DIR / "handoff" / ".relink_targeted.lock"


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


def run_relink(apply: bool = False) -> None:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        prompts = load_prompt_bundle(cfg, vindex)
        if prompts.link_blacklist:
            vindex.apply_blacklist(prompts.link_blacklist)
        linker = EntityLinker(vindex, prompts)

        targets: list[Path] = []
        seen: set[Path] = set()

        def add_t(p: Path | None) -> None:
            if p and p.exists():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    targets.append(p)

        for stem in ("машин", "Бенз", "Автосервис", "Требуется сделать в машине", "Движение финансов в декабре 2026"):
            add_t(vindex.find_note(stem))

        today = date.today()
        for delta in range(-3, 15):
            d = today + timedelta(days=delta)
            add_t(cfg.daily_dir / f"{d.strftime(cfg.date_format)}.md")

        mon = today - timedelta(days=today.weekday())
        week_name = f"неделя с {mon.strftime(cfg.date_format)} по {(mon + timedelta(days=6)).strftime(cfg.date_format)}"
        add_t(vindex.find_note(week_name) or (cfg.goals_dir / f"{week_name}.md"))

        updated_files = 0
        for path in targets:
            raw = path.read_text(encoding="utf-8-sig", errors="ignore")
            fm, body = split_frontmatter(raw)
            linked_body = vindex.reconcile_wikilinks(linker.link_text(body))
            new_raw = (fm + linked_body) if fm else linked_body
            if new_raw != raw:
                updated_files += 1
                if apply:
                    backup_file(path, tag="relink")
                    atomic_write_text(path, new_raw)
                print(f"– {path.name}: восстановлены кликабельные ссылки", flush=True)

        print(
            f"[RELINK] Режим: {'ПРИМЕНЕНИЕ' if apply else 'ПРОВЕРКА'} | проверено файлов: {len(targets)}, обновлено: {updated_files}",
            flush=True,
        )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Восстановление вики-ссылок в ключевых заметках")
    parser.add_argument("--apply", action="store_true", help="Применить изменения")
    args = parser.parse_args()
    run_relink(apply=args.apply)


if __name__ == "__main__":
    main()
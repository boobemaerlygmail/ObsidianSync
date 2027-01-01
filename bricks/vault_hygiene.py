import os
import shutil
from collections import defaultdict
from pathlib import Path

from lego_core import (
    PASSWORD_FILE_RE,
    SKIP_DIR_NAMES,
    Config,
    atomic_write_text,
    backup_file,
    log,
    norm_key,
    parse_note_date,
    split_frontmatter,
)


def _body_clean(path: Path) -> str:
    raw = path.read_text(encoding="utf-8-sig", errors="ignore")
    return split_frontmatter(raw)[1].strip()


def run_vault_hygiene(cfg: Config, apply: bool = False, merge_collisions: bool = False) -> dict:
    cfg.daily_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, list] = {
        "safe_move": [], "empty_root_dup": [], "empty_daily_dup": [], "collisions": [],
        "long_paths": [], "unencrypted_passwords": [], "dup_stems": [],
    }

    stems_map: dict[str, list[Path]] = defaultdict(list)
    for dirpath, dirnames, filenames in os.walk(cfg.vault_root):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIR_NAMES and not d.startswith(".")]
        cur = Path(dirpath)
        for fn in filenames:
            p = cur / fn
            if len(str(p)) > 220:
                report["long_paths"].append(p)
            if fn.lower().endswith(".md"):
                stems_map[norm_key(p.stem)].append(p)
                if PASSWORD_FILE_RE.search(p.stem):
                    report["unencrypted_passwords"].append(p)

    report["dup_stems"] = [paths for paths in stems_map.values() if len(paths) > 1]

    if cfg.vault_root.resolve() != cfg.daily_dir.resolve():
        for md in sorted(cfg.vault_root.glob("*.md")):
            if parse_note_date(md.stem, cfg.date_format) is None:
                continue
            dst = cfg.daily_dir / md.name
            if not dst.exists():
                report["safe_move"].append(md)
            else:
                r_len, d_len = len(_body_clean(md)), len(_body_clean(dst))
                if r_len < 40 and d_len >= 40:
                    report["empty_root_dup"].append(md)
                elif d_len < 40 and r_len >= 40:
                    report["empty_daily_dup"].append(md)
                elif r_len == 0 and d_len == 0:
                    report["empty_root_dup"].append(md)
                else:
                    report["collisions"].append(md)

    log.info(
        "=== ПОЛНЫЙ АУДИТ VAULT (%s) ===\n"
        "  Дат в корне для чистого переноса в %s: %d\n"
        "  Пустых дублей в корне (убрать с бэкапом): %d\n"
        "  Пустых дублей в %s (заменить из корня): %d\n"
        "  Коллизий дат (текст в обоих файлах): %d\n"
        "  Дублей имен заметок по всему Vault: %d\n"
        "  Длинных путей (>220 симв.): %d\n"
        "  Незашифрованных .md файлов паролей/аккаунтов: %d",
        "ПРИМЕНЕНИЕ" if apply else "ПРОСМОТР",
        cfg.daily_dir.name, len(report["safe_move"]), len(report["empty_root_dup"]),
        cfg.daily_dir.name, len(report["empty_daily_dup"]), len(report["collisions"]),
        len(report["dup_stems"]), len(report["long_paths"]), len(report["unencrypted_passwords"]),
    )
    for col in report["collisions"][:20]:
        dst = cfg.daily_dir / col.name
        log.warning("  КОЛЛИЗИЯ: %s (корень: %d симв., %s: %d симв.)", col.name, len(_body_clean(col)), cfg.daily_dir.name, len(_body_clean(dst)))

    if not apply:
        return report

    for md in report["safe_move"]:
        shutil.move(str(md), str(cfg.daily_dir / md.name))
    for md in report["empty_root_dup"]:
        backup_file(md, tag="rootdup")
        md.unlink()
    for md in report["empty_daily_dup"]:
        dst = cfg.daily_dir / md.name
        backup_file(dst, tag="dailyempty")
        shutil.move(str(md), str(dst))

    merged_cnt = 0
    if merge_collisions:
        for md in report["collisions"]:
            dst = cfg.daily_dir / md.name
            backup_file(md, tag="col_root")
            backup_file(dst, tag="col_daily")
            dst_raw = dst.read_text(encoding="utf-8-sig", errors="ignore").rstrip()
            root_body = _body_clean(md)
            if root_body and root_body not in dst_raw:
                combined = f"{dst_raw}\n\n---\n\n## 📦 Перенесено из корневого дубля\n\n{root_body}\n"
                atomic_write_text(dst, combined)
            md.unlink()
            merged_cnt += 1

    log.info(
        "Гигиена завершена. Перенесено: %d | автослито коллизий: %d | осталось коллизий: %d.",
        len(report["safe_move"]) + len(report["empty_daily_dup"]),
        merged_cnt,
        0 if merge_collisions else len(report["collisions"]),
    )
    return report
def run_vault_relink(cfg: Config, apply: bool = False, include_daily: bool = True, limit: int = 0) -> dict:
    """Системная офлайн-автолинковка всего массива Obsidian Vault с дифф-предпросмотром и защитой кода/URL/YAML."""
    from datetime import date as _date
    from bricks.entity_linker import EntityLinker
    from bricks.prompt_loader import load_prompt_bundle
    from lego_core import FENCE, FullVaultIndex, auto_link_dates, split_frontmatter

    vindex = FullVaultIndex.build(cfg)
    prompts = load_prompt_bundle(cfg, vindex)
    if prompts.link_blacklist:
        vindex.apply_blacklist(prompts.link_blacklist)
    linker = EntityLinker(vindex, prompts)

    today = _date.today()
    targets: list[Path] = []
    seen_res: set[Path] = set()

    for _, md in sorted(vindex.regular_notes, key=lambda x: str(x[1]).lower()):
        if norm_key(md.stem) in ("системные инструкции lego", "glossary"):
            continue
        if md.resolve() not in seen_res:
            seen_res.add(md.resolve())
            targets.append(md)

    if include_daily:
        for d_val, md in sorted(vindex.dated_notes.items()):
            if d_val > today:
                continue
            if md.exists() and md.resolve() not in seen_res:
                seen_res.add(md.resolve())
                targets.append(md)

    if limit and limit > 0:
        targets = targets[:limit]

    changed_files = 0
    total_links_added = 0
    diff_samples: list[tuple[str, str, str]] = []

    for md in targets:
        try:
            raw = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        if not raw.strip():
            continue

        fm, body = split_frontmatter(raw)
        lines = body.splitlines(keepends=True)
        out_lines: list[str] = []
        in_fence = False

        for ln in lines:
            if ln.lstrip().startswith(FENCE):
                in_fence = not in_fence
                out_lines.append(ln)
                continue
            if in_fence or not ln.strip():
                out_lines.append(ln)
                continue
            s = ln.strip()
            if s.startswith("<!--") or s.startswith("---") or (s.startswith("|") and set(s.replace("|", "").replace(":", "").replace("-", "").strip()) == set()):
                out_lines.append(ln)
                continue

            eol = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
            core = ln[:-len(eol)] if eol else ln
            linked = auto_link_dates(vindex.reconcile_wikilinks(linker.link_text(core)))
            if linked != core and len(diff_samples) < 8:
                rel = str(md.relative_to(cfg.vault_root)).replace("\\", "/")
                diff_samples.append((rel, core.strip()[:100], linked.strip()[:120]))
            out_lines.append(linked + eol)

        new_text = (fm + "".join(out_lines)) if fm else "".join(out_lines)
        added = max(0, new_text.count("[[") - raw.count("[["))
        if new_text != raw and added > 0:
            changed_files += 1
            total_links_added += added
            if apply:
                backup_file(md, tag="relink_vault")
                atomic_write_text(md, new_text)

    mode_lbl = "ПРИМЕНЕНО" if apply else "ПРЕДПРОСМОТР (без записи)"
    print(f"[RELINK_VAULT] {mode_lbl} | проверено: {len(targets)} | к обновлению: {changed_files} файлов | новых кликабельных ссылок: +{total_links_added}")
    if diff_samples:
        print("[RELINK_VAULT] Примеры замен (ДО -> ПОСЛЕ):")
        for rel, before_s, after_s in diff_samples:
            print(f"  * {rel}")
            print(f"    ДО:    {before_s}")
            print(f"    ПОСЛЕ: {after_s}")
    return {"checked": len(targets), "changed_files": changed_files, "links_added": total_links_added}

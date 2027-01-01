from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

PIPE = chr(124)


def _alt(parts: list[str]) -> str:
    return "(?:" + PIPE.join(parts) + ")"


SKIP_VAULT_DIRS = {".obsidian", ".trash", ".git", ".stfolder", "node_modules", "__pycache__", "copilot"}
SKIP_PROJ_DIRS  = {".git", ".venv", "venv", "__pycache__", "handoff", "backups", "_archive_legacy", "node_modules", "_tmp"}

CONFLICT_RE = re.compile(
    _alt([r"conflicted\s+copy", r"sync-conflict", r"\([1-9]\d?\)$", r"\bкопия\b", r"\bcopy\b", r"_\d{8}_\d{6}"]),
    flags=re.IGNORECASE,
)
DATE_STEM_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")


def safe_parse_dmy(stem: str) -> Optional[dt.date]:
    if not DATE_STEM_RE.match(stem):
        return None
    try:
        return dt.datetime.strptime(stem, "%d.%m.%Y").date()
    except ValueError:
        return None


def norm_stem(stem: str) -> str:
    s = stem.lower().replace("ё", "е").strip()
    s = re.sub(r"\s+года$", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


def load_allowlist(project_root: Path) -> tuple[set[str], set[str]]:
    cfg_p = project_root / "config" / "vault_gate_allowlist.json"
    if not cfg_p.exists():
        return set(), set()
    try:
        data = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
        bad = {str(x).replace("/", "\\").lower() for x in (data.get("accepted_bad_dates") or [])}
        fuz = {norm_stem(str(x)) for x in (data.get("accepted_fuzzy_dups") or [])}
        return bad, fuz
    except Exception:
        return set(), set()


def run_quality_check(project_root: Path, vault_root: Path) -> dict:
    acc_bad, acc_fuz = load_allowlist(project_root)
    exact_map: dict[str, list[Path]] = defaultdict(list)
    fuzzy_map: dict[str, list[Path]] = defaultdict(list)
    conflicts: list[Path] = []
    bad_dates: list[str] = []
    accepted_count = 0
    total_md = 0

    for root, dirs, files in os.walk(vault_root):
        dirs[:] = [d for d in dirs if d not in SKIP_VAULT_DIRS and not d.startswith(".")]
        rpath = Path(root)
        for fname in files:
            if not fname.lower().endswith(".md"):
                continue
            p = rpath / fname
            total_md += 1
            exact_map[p.stem.lower()].append(p)
            fuzzy_map[norm_stem(p.stem)].append(p)
            if CONFLICT_RE.search(p.stem):
                conflicts.append(p)
            if DATE_STEM_RE.match(p.stem) and safe_parse_dmy(p.stem) is None:
                rel_win = str(p.relative_to(vault_root)).replace("/", "\\")
                if rel_win.lower() in acc_bad:
                    accepted_count += 1
                else:
                    bad_dates.append(rel_win)

    exact_dups = {k: v for k, v in exact_map.items() if len(v) > 1}
    fuzzy_dups = {}
    for k, v in fuzzy_map.items():
        if len(v) > 1 and len({x.stem.lower() for x in v}) > 1:
            if k in acc_fuz:
                accepted_count += 1
            else:
                fuzzy_dups[k] = v

    total_py = 0
    shadowed_lines = 0
    unprotected_strptime = []
    skip_gaps: list[str] = []
    syntax_errs: list[str] = []
    orig_wrappers: list[str] = []

    for root, dirs, files in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in SKIP_PROJ_DIRS]
        for fname in sorted(files):
            if not fname.endswith(".py"):
                continue
            p = Path(root) / fname
            rel = str(p.relative_to(project_root)).replace("\\", "/")
            total_py += 1
            raw = p.read_text(encoding="utf-8-sig", errors="ignore")
            try:
                tree = ast.parse(raw, filename=rel)
            except SyntaxError as exc:
                syntax_errs.append(f"{rel}: {exc}")
                continue

            top_defs: dict[str, list[tuple[int, int]]] = defaultdict(list)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    top_defs[node.name].append((node.lineno, getattr(node, "end_lineno", node.lineno)))
            for spans in top_defs.values():
                if len(spans) > 1:
                    shadowed_lines += sum((e - s + 1) for s, e in spans[:-1])

            parent_map: dict[ast.AST, ast.AST] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for _tgt in node.targets:
                        if isinstance(_tgt, ast.Name) and _tgt.id.startswith('_ORIG_'):
                            orig_wrappers.append(f'{rel}:{node.lineno}:{_tgt.id}')
                for ch in ast.iter_child_nodes(node):
                    parent_map[ch] = node
            lines = raw.splitlines()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    is_s = (isinstance(fn, ast.Attribute) and fn.attr == "strptime") or (isinstance(fn, ast.Name) and fn.id == "strptime")
                    if is_s and 0 < node.lineno <= len(lines) and "%d.%m.%Y" in lines[node.lineno - 1]:
                        cur = node
                        in_try = False
                        while cur in parent_map:
                            cur = parent_map[cur]
                            if isinstance(cur, ast.Try):
                                in_try = True
                                break
                        if not in_try:
                            unprotected_strptime.append(f"{rel}:{node.lineno}")

            if rel == "bricks/daily_changes.py":
                if 't.get("tx_type") != "expense"' in raw or 't.get("tx_type") == "expense"' in raw:
                    skip_gaps.append(f"{rel}:expense_sign_bug")
            if ("SKIP_SECTION_RE" in raw or "_COACH_SKIP_HEADING" in raw or "_scan_markdown_open_tasks" in raw or "SKIP_DIARY_SECTIONS" in raw):
                if "задачи и планы" not in raw.lower() and r"задачи\s+и\s+планы" not in raw.lower():
                    skip_gaps.append(rel)

    return {
        "total_md": total_md,
        "exact_dups": len(exact_dups),
        "fuzzy_dups": len(fuzzy_dups),
        "conflicts": len(conflicts),
        "bad_dates": bad_dates,
        "accepted_archive": accepted_count,
        "total_py": total_py,
        "shadowed_lines": shadowed_lines,
        "unprotected_strptime": unprotected_strptime,
        "skip_gaps": skip_gaps,
        "syntax_errs": syntax_errs,
        "orig_wrappers": orig_wrappers,
    }


def check_content_integrity(project_root: Path, vault_root: Path) -> dict:
    """Контентный шлюз дублей и целостности Планирования + Финансирования (v8.2 Final)."""
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from bricks.dedup_core import (
        are_blocks_duplicate,
        are_tasks_duplicate,
        collect_active_vault_notes,
        collect_done_tasks_from_dirs,
        find_duplicate_h2_headings,
        has_strict_done_evidence,
        is_fin_mirror_duplicate,
        is_garbage_task_line,
        strip_md_plain,
    )

    today = dt.date.today()
    daily_dir = vault_root / "Дневник"
    goals_dir = vault_root / "Обучение" / "Цели"
    tid_rx = re.compile(r"[ \t]+\^t\d{2,5}\.?")
    cb_rx = re.compile(r"^([ \t]*[-*]\s+)\[([ xX/\-])\]\s+(.+)$")
    clean_rx = re.compile(_alt([r"уборк\w*", r"промыт\w*\s+(?:все\s+)?пол", r"протерт\w*\s+пыль", r"промыт\w*\s+унитаз"]), flags=re.IGNORECASE)
    rub_rx = re.compile(r"\d\s*" + _alt([r"руб\.?", r"р\.", "₽"]), flags=re.IGNORECASE)
    atm_rx = re.compile(_alt([r"банкомат\w*", r"на\s+сч[её]т\s+карт\w*", r"сняти[ея]\s+наличн\w*"]), flags=re.IGNORECASE)
    op_rx = re.compile(r"^-\s+([+\-])(\d[\d\s]{0,9}(?:[.,]\d{1,2})?)\s*" + _alt([r"руб\.?", r"р\.", "₽"]) + r"\s*[-–:]?\s*(.*)$", flags=re.IGNORECASE)
    sem_stop = {"руб", "наличные", "наличными", "карта", "карту", "перевод", "покупка", "оплата", "расход", "доход", "прочее", "движение", "средств", "повседневные", "траты"}

    from bricks.dedup_core import simple_ru_stem
    def _fin_toks(s: str) -> set[str]:
        plain = strip_md_plain(s).lower().replace("ё", "е")
        return {simple_ru_stem(w) for w in re.findall(r"[а-яa-z]{4,}", plain) if w not in sem_stop}

    corrupted_markers: list[str] = []
    active_prio_dups: list[str] = []
    hist_prio_dups_diag: list[str] = []
    theme_fin_noise: list[str] = []
    done_pool_30d = collect_done_tasks_from_dirs(daily_dir, goals_dir, ref_day=today, lookback_days=30)

    for off in range(14):
        d = today - dt.timedelta(days=off)
        dp = daily_dir / f"{d.strftime('%d.%m.%Y')}.md"
        if not dp.exists():
            continue
        lines = dp.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        in_prio = False
        in_summary = False
        in_code = False
        prio_blocks: list[tuple[int, str, list[str]]] = []
        cur_cat = ""
        cur_sum_theme = ""
        i = 0
        while i < len(lines):
            ln = lines[i]
            st = ln.strip()
            if st.startswith("```"):
                in_code = not in_code
                i += 1
                continue
            if in_code:
                i += 1
                continue
            if tid_rx.search(ln):
                corrupted_markers.append(f"{dp.name}:L{i + 1}")
            if st.startswith("#"):
                in_prio = "приоритетные задачи" in st.lower()
                in_summary = "итоги и мысли" in st.lower()
                cur_cat = ""
                cur_sum_theme = ""
                i += 1
                continue
            if in_summary:
                if st.startswith("**") and st.endswith(":"):
                    cur_sum_theme = strip_md_plain(st).lower()
                elif off < 7 and "финансовый учет" in cur_sum_theme and clean_rx.search(st) and not rub_rx.search(st):
                    theme_fin_noise.append(f"{dp.name}:L{i + 1}")
            if in_prio:
                if st.startswith("**") and st.endswith(":"):
                    cur_cat = strip_md_plain(st).lower()
                    i += 1
                    continue
                if not ln.startswith(("\t", "  ")) and cb_rx.match(ln):
                    blk = [ln]
                    j = i + 1
                    while j < len(lines) and lines[j].startswith(("\t", "  ")):
                        if lines[j].strip():
                            blk.append(lines[j])
                        j += 1
                    prio_blocks.append((i + 1, cur_cat, blk))
                    i = j
                    continue
            i += 1

        if len(prio_blocks) > 1:
            for a_i in range(len(prio_blocks)):
                for b_i in range(a_i + 1, len(prio_blocks)):
                    l1, c1, b1 = prio_blocks[a_i]
                    l2, c2, b2 = prio_blocks[b_i]
                    ok_b, kind_b = are_blocks_duplicate(b1, b2, same_category=(c1 == c2))
                    if ok_b:
                        rec_s = f"{dp.name}:L{l1}-L{l2}({kind_b})"
                        if off < 3:
                            active_prio_dups.append(rec_s)
                        else:
                            hist_prio_dups_diag.append(rec_s)

    paused_garbage: list[str] = []
    paused_zombies: list[str] = []
    ctrl_p = next((p for p in vault_root.rglob("Контроль и отложенные задачи.md") if ".trash" not in str(p).lower()), None)
    if ctrl_p and ctrl_p.exists():
        c_lines = ctrl_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
        in_p = False
        i = 0
        while i < len(c_lines):
            ln = c_lines[i]
            if tid_rx.search(ln):
                corrupted_markers.append(f"{ctrl_p.name}:L{i + 1}")
            if ln.strip().startswith("## "):
                in_p = "отложен" in ln.lower()
                i += 1
                continue
            if in_p and not ln.startswith(("\t", "  ")) and re.match(r"^[-*]\s+\[[ /]\]\s+", ln):
                blk = [ln]
                j = i + 1
                while j < len(c_lines) and c_lines[j].startswith(("\t", "  ")):
                    blk.append(c_lines[j])
                    j += 1
                if is_garbage_task_line(ln):
                    paused_garbage.append(f"L{i + 1}:{strip_md_plain(ln)[:40]}")
                else:
                    sub_ctx = " ".join(blk[1:])
                    if has_strict_done_evidence(ln) or (sub_ctx and has_strict_done_evidence(sub_ctx)):
                        paused_zombies.append(f"L{i + 1}:{strip_md_plain(ln)[:40]}(strict_done)")
                    else:
                        for dn in done_pool_30d:
                            ok_z, kind_z = are_tasks_duplicate(ln, dn, extra_context_a=sub_ctx)
                            if ok_z:
                                paused_zombies.append(f"L{i + 1}:{strip_md_plain(ln)[:40]}({kind_z})")
                                break
                i = j
                continue
            i += 1

    fin_date_dups = 0
    fin_p = next((p for p in vault_root.rglob("Финансовый учет.md") if ".trash" not in str(p).lower()), None)
    if fin_p and fin_p.exists():
        d_cnt: dict[str, int] = defaultdict(int)
        for ln in fin_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            m_d = re.match(r"^(?:[-*•–]\s*)?(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?\s+[+\-]", ln.strip())
            if m_d:
                d_cnt[m_d.group(1)] += 1
        fin_date_dups = sum(1 for v in d_cnt.values() if v >= 3)

    m_prep_map = {1:"январе",2:"феврале",3:"марте",4:"апреле",5:"мае",6:"июне",7:"июле",8:"августе",9:"сентябре",10:"октябре",11:"ноябре",12:"декабре"}
    fin_atm_leaks: list[str] = []
    fin_mirror_dups: list[str] = []
    seen_mov: set[Path] = set()
    scan_yms = [(today.year, m_i) for m_i in range(today.month, 0, -1)]
    if today.month == 1 and today.day <= 10:
        scan_yms.extend([(today.year - 1, m_i) for m_i in range(12, 0, -1)])

    for y_s, m_s in scan_yms:
        mp_nm = m_prep_map[m_s]
        mov_p = next((p for p in vault_root.rglob(f"Движение финансов в {mp_nm} {y_s}*.md") if ".trash" not in str(p).lower()), None)
        if not mov_p or not mov_p.exists() or mov_p.resolve() in seen_mov:
            continue
        seen_mov.add(mov_p.resolve())
        cur_d_m = ""
        by_d_ops: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for idx_m, ln_m in enumerate(mov_p.read_text(encoding="utf-8-sig", errors="ignore").splitlines(), 1):
            sm = ln_m.strip()
            dm = re.match(r"^(?:\[\[)?(\d{2}\.\d{2}\.\d{4})(?:\]\])?$", sm)
            if dm:
                cur_d_m = dm.group(1)
                continue
            if sm.startswith("- "):
                if atm_rx.search(sm):
                    fin_atm_leaks.append(f"{mov_p.name}:L{idx_m}")
                mo = op_rx.match(sm)
                if mo and cur_d_m:
                    am = round(float(re.sub(r"\s+", "", mo.group(2)).replace(",", ".")) * 100)
                    d_ch = "in" if mo.group(1) == "+" else "out"
                    by_d_ops[cur_d_m].append((d_ch, am, mo.group(3)))
        for dk, ops in by_d_ops.items():
            for ii in range(len(ops)):
                for jj in range(ii + 1, len(ops)):
                    d1, a1, tx1 = ops[ii]
                    d2, a2, tx2 = ops[jj]
                    if is_fin_mirror_duplicate(d1, a1, tx1, d2, a2, tx2):
                        fin_mirror_dups.append(f"{mov_p.stem}:{dk}:{a1/100:.0f}")

    dup_h2_headings: list[str] = []
    for _md_h2 in collect_active_vault_notes(vault_root, ref_day=today):
        _dups_h2 = find_duplicate_h2_headings(_md_h2.read_text(encoding="utf-8-sig", errors="ignore"))
        if _dups_h2:
            dup_h2_headings.append(f"{_md_h2.name}:{_dups_h2[0]}")

    return {
        "corrupted_markers": corrupted_markers,
        "paused_garbage": paused_garbage,
        "paused_zombies": paused_zombies,
        "active_prio_dups": active_prio_dups,
        "hist_prio_dups_diag": hist_prio_dups_diag,
        "fin_date_dups": fin_date_dups,
        "fin_atm_leaks": fin_atm_leaks,
        "fin_mirror_dups": fin_mirror_dups,
        "theme_fin_noise": theme_fin_noise,
        "dup_h2_headings": dup_h2_headings,
    }


def evaluate_all_gates(project_root: Path, vault_root: Path) -> dict:
    """SSOT-оракул всех 4 барьеров качества (VAULT, CODE, STORAGE, CONTENT) для CLI и system_pipeline."""
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from bricks.storage_paths import check_storage_hygiene

    st = run_quality_check(project_root, vault_root)
    sh = check_storage_hygiene(project_root)
    ct = check_content_integrity(project_root, vault_root)

    failures: list[str] = []
    if st["syntax_errs"]:
        failures.append(f"syntax_err={len(st['syntax_errs'])}")
    if st["unprotected_strptime"]:
        failures.append(f"unprotected_strptime={len(st['unprotected_strptime'])}")
    if st["skip_gaps"]:
        failures.append(f"skip_gaps={st['skip_gaps']}")
    if st["shadowed_lines"] > 0:
        failures.append(f"shadowed_lines={st['shadowed_lines']}")
    if st.get("orig_wrappers"):
        failures.append(f"orig_wrappers={len(st['orig_wrappers'])}")
    if sh:
        failures.append(f"tmp_leaks={len(sh)}")
    for k_c in ("corrupted_markers", "paused_garbage", "paused_zombies", "active_prio_dups", "fin_atm_leaks", "fin_mirror_dups", "theme_fin_noise", "dup_h2_headings"):
        if ct.get(k_c):
            failures.append(f"{k_c}={len(ct[k_c])}")
    if ct.get("fin_date_dups", 0) > 0:
        failures.append(f"fin_date_dups={ct['fin_date_dups']}")

    summary_lines = [
        f"[GATE VAULT] md={st['total_md']} ; exact_dups={st['exact_dups']} ; fuzzy_dups={st['fuzzy_dups']} ; conflicts={st['conflicts']} ; bad_dates={st['bad_dates']} ; accepted_archive={st['accepted_archive']}",
        f"[GATE CODE]  py={st['total_py']} ; syntax_err={len(st['syntax_errs'])} ; unprotected_strptime={st['unprotected_strptime']} ; skip_gaps={st['skip_gaps']} ; shadowed_lines={st['shadowed_lines']} ; orig_wrappers={len(st.get('orig_wrappers') or [])}",
        f"[GATE STORAGE] tmp_leaks={len(sh)}" + (f" ; items={sh[:5]}" if sh else ""),
        (
            f"[GATE CONTENT] corrupted_markers={len(ct['corrupted_markers'])} ; "
            f"paused_garbage={len(ct['paused_garbage'])} ; "
            f"paused_zombies={len(ct['paused_zombies'])} ; "
            f"active_prio_dups={len(ct['active_prio_dups'])} ; "
            f"fin_date_dups={ct['fin_date_dups']} ; "
            f"fin_atm_leaks={len(ct['fin_atm_leaks'])} ; "
            f"fin_mirror_dups={len(ct['fin_mirror_dups'])} ; "
            f"theme_fin_noise={len(ct['theme_fin_noise'])} ; "
            f"dup_h2_headings={len(ct['dup_h2_headings'])}"
        ),
    ]

    details: dict[str, list[str]] = {}
    for k_d in ("corrupted_markers", "paused_garbage", "paused_zombies", "active_prio_dups", "fin_atm_leaks", "fin_mirror_dups", "theme_fin_noise", "dup_h2_headings"):
        if ct.get(k_d):
            details[k_d] = list(ct[k_d][:5])
    if st.get("orig_wrappers"):
        details["orig_wrappers"] = list(st["orig_wrappers"][:5])

    return {
        "passed": len(failures) == 0,
        "failures": failures,
        "summary_lines": summary_lines,
        "details": details,
        "vault_code": st,
        "storage_violations": sh,
        "content": ct,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="ObsidianSync Pro Quality Gate (Contour B SSOT)")
    ap.add_argument("--project", default=r"C:\ObsidianSync")
    ap.add_argument("--vault", default=r"C:\Users\User\Documents\Obsidian Vault")
    args = ap.parse_args()

    ev = evaluate_all_gates(Path(args.project), Path(args.vault))
    for ln in ev["summary_lines"]:
        print(ln)
    for k_d, vals in ev["details"].items():
        print(f"  [FAIL {k_d}] {vals}")
    return 0 if ev["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

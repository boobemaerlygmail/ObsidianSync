from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from bricks.core_domain import (
    CASCADE_END,
    CASCADE_START,
    COACH_END,
    COACH_START,
    MONTHS_RU,
    CoreContext,
    PALGuard,
    build_vault_snapshot,
    run_pii_static_lint,
)
from bricks.product_core_config import (
    build_universal_template_profile,
    ensure_template_profile,
    init_empty_vault_skeleton,
    load_core_profile,
    save_core_profile,
)
from lego_core import atomic_write_text

# ==============================================================================
# UNIFIED_CORE_ORCHESTRATOR v2.0 (Релиз v7.1 — A2+B2+C2+D2+E2, 0 PII)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
HANDOFF_DIR = BASE_DIR / "handoff"
V71_AUDIT_MD_PATH = HANDOFF_DIR / "v71_unified_core_and_e2e_audit.md"
PRODUCT_SPEC_MD_PATH = HANDOFF_DIR / "PRODUCT_CORE_BLUEPRINT_v71.md"

_IN_UNIFIED_CYCLE = False

PORTABLE_CORE_FILES = [
    "core_domain.py",
    "product_core_config.py",
    "finance_task_bridge.py",
    "unified_core_orchestrator.py",
    "goal_cascade_engine.py",
    "operator_intelligence_engine.py",
    "chrono_sync_engine.py",
    "operator_rhythm_engine.py",
    "receipt_reconcile_policy.py",
    "cognitive_bias_guard.py",
]

LEGACY_BRICKS_AUDIT: list[str] = []

NODE_HARNESS_JS = r"""
const fs = require("fs");
const path = require("path");

const VAULT_ROOT = process.env.V71_VAULT_ROOT;
const PAGE_REL = process.env.V71_PAGE_REL;
const REF_ISO = process.env.V71_REF_ISO;
const JS_FILE = process.env.V71_JS_FILE;

class MockDate {
    constructor(iso) {
        const [y, m, d] = iso.split("-").map(Number);
        this.year = y; this.month = m; this.day = d;
        const jsd = new Date(Date.UTC(y, m - 1, d));
        const wd = jsd.getUTCDay();
        this.weekday = wd === 0 ? 7 : wd;
    }
    _shift(days) {
        const jsd = new Date(Date.UTC(this.year, this.month - 1, this.day + days));
        const y = jsd.getUTCFullYear();
        const m = String(jsd.getUTCMonth() + 1).padStart(2, "0");
        const d = String(jsd.getUTCDate()).padStart(2, "0");
        return new MockDate(`${y}-${m}-${d}`);
    }
    minus(obj) { return this._shift(-(obj.days || 0)); }
    plus(obj) { return this._shift(obj.days || 0); }
    toFormat(fmt) {
        const dd = String(this.day).padStart(2, "0");
        const mm = String(this.month).padStart(2, "0");
        return fmt.replace("dd", dd).replace("MM", mm).replace("yyyy", String(this.year));
    }
}

const allMdFiles = [];
function walk(dir) {
    if (!fs.existsSync(dir)) return;
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
        if (ent.name.startsWith(".")) continue;
        const full = path.join(dir, ent.name);
        if (ent.isDirectory()) walk(full);
        else if (ent.name.endsWith(".md")) {
            allMdFiles.push({ full, rel: path.relative(VAULT_ROOT, full).replace(/\\/g, "/"), stem: ent.name.slice(0, -3) });
        }
    }
}
walk(VAULT_ROOT);

function findFile(query) {
    const q = String(query || "").replace(/\\/g, "/").replace(/\.md$/i, "");
    const ql = q.toLowerCase();
    return allMdFiles.find(f => f.rel.slice(0, -3).toLowerCase() === ql) || allMdFiles.find(f => f.stem.toLowerCase() === ql) || null;
}

const out = { paragraphs: [], headers: [], details: [], errors: [] };
// V72C_DOM_SUMMARY_CAPTURE
function makeEl(tag, text) {
    return { tag, _tc: text || "", get textContent(){ return this._tc; }, set textContent(v){ this._tc = String(v || ""); if (this.tag === "summary") out.details.push(this._tc); }, innerHTML: text || "", style: { cssText: "" }, children: [], appendChild(c){ this.children.push(c); }, addEventListener(){} };
}
global.document = { createElement: (t) => makeEl(t, "") };
global.app = {
    vault: {
        getAbstractFileByPath: (p) => { const f = findFile(p); return f ? { path: f.rel } : null; },
        read: async (f) => { const found = findFile(f.path || f); return found ? fs.readFileSync(found.full, "utf8") : ""; },
        createFolder: async () => {},
        create: async (p) => ({ path: p }),
    },
    workspace: { getLeaf: () => ({ openFile: async () => {} }) },
};
global.dv = {
    current: () => ({ date: new MockDate(REF_ISO), file: { path: PAGE_REL, name: path.basename(PAGE_REL, ".md") } }),
    date: (iso) => new MockDate(iso),
    page: (q) => { const f = findFile(q); return f ? { file: { path: f.rel, name: f.stem } } : null; },
    fileLink: (p, _e, alias) => `[[${alias || p}]]`,
    header: (_lvl, txt) => out.headers.push(String(txt)),
    paragraph: (txt) => out.paragraphs.push(String(txt)),
    el: (tag, html) => {
        if (tag === "details") out.details.push(String(html));
        return makeEl(tag, String(html));
    },
    io: {
        load: async (rel) => {
            const f = findFile(rel);
            return f ? fs.readFileSync(f.full, "utf8") : "";
        },
    },
};

const code = fs.readFileSync(JS_FILE, "utf8");
(async () => {
    try {
        const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
        const fn = new AsyncFunction("dv", "app", "document", code);
        await fn(global.dv, global.app, global.document);
        process.stdout.write(JSON.stringify(out));
    } catch (err) {
        out.errors.push(`${err.name}: ${err.message}`);
        process.stdout.write(JSON.stringify(out));
        process.exitCode = 1;
    }
})();
"""


def _run_operator_auto_calibration(profile: dict[str, Any], oi_res: dict[str, Any], today: date) -> dict[str, Any]:
    prof_stats = oi_res.get("profile") or {}
    t14 = prof_stats.get("tasks_14d") or {}
    fa = prof_stats.get("focus_allocation_14d") or {}
    closure_pct = int(t14.get("closure_rate_pct") or 0)
    avg_dei = int(prof_stats.get("avg_dei_7d") or 0)
    whirl_pct = int(fa.get("whirlwind_pct") or 0)

    recommended_wip = 2 if (closure_pct < 35 or avg_dei < 45 or whirl_pct >= 50) else 3
    ks_list = prof_stats.get("keystone_upgrade_targets") or []
    ks_top = ks_list[0] if ks_list else None

    cal_snap = {
        "calibrated_at": str(today),
        "recommended_daily_mit": recommended_wip,
        "avg_dei_7d": avg_dei,
        "closure_rate_14d_pct": closure_pct,
        "whirlwind_14d_pct": whirl_pct,
        "keystone_habit": ks_top.get("habit") if ks_top else None,
        "keystone_dei_lift": ks_top.get("dei_lift") if ks_top else 0.0,
        "primary_bottleneck": ((oi_res.get("environment") or {}).get("primary_bottleneck") or {}).get("title", ""),
    }
    cal = dict(profile.get("calibration") or {})
    cal["auto_calibrated_wip"] = recommended_wip
    cal["last_calibration"] = cal_snap
    profile["calibration"] = cal
    return cal_snap


def run_unified_daily_cycle(
    cfg: Any,
    vindex: Any,
    ref_day: Optional[date] = None,
    write_notes: bool = True,
    sync_reminders: bool = True,
) -> dict[str, Any]:
    global _IN_UNIFIED_CYCLE
    if _IN_UNIFIED_CYCLE:
        return {"skipped_reentrant": True}

    _IN_UNIFIED_CYCLE = True
    today = ref_day or date.today()
    steps_log: list[dict[str, Any]] = []
    results: dict[str, Any] = {}

    try:
        ensure_template_profile(HANDOFF_DIR)
        profile = load_core_profile()
        ctx = CoreContext.from_legacy(cfg, vindex, profile=profile, handoff_dir=HANDOFF_DIR)
        results["profile_id"] = profile.get("profile_id")
        steps_log.append({"step": "1_core_context_and_profile", "status": "OK", "detail": str(profile.get("profile_id"))})

        try:
            from bricks.ikigai_task_governor import propagate_status_across_plans
            propagate_status_across_plans(cfg, vindex)
            steps_log.append({"step": "2_ikigai_propagate", "status": "OK", "detail": "synced"})
        except Exception as exc:
            steps_log.append({"step": "2_ikigai_propagate", "status": "WARN", "detail": str(exc)})

        try:
            from bricks.chrono_sync_engine import run_unified_chrono_sync
            ch_res = run_unified_chrono_sync(cfg, vindex, ref_day=today, write_notes=write_notes, cascade_downstream=False)
            results["chrono"] = ch_res
            steps_log.append({
                "step": "3_chrono_sync",
                "status": "OK" if ch_res["pal_verification"]["passed"] else "WARN",
                "detail": f"done={ch_res['counts']['done']}/{ch_res['counts']['total']}",
            })
        except Exception as exc:
            steps_log.append({"step": "3_chrono_sync", "status": "ERR", "detail": str(exc)})

        try:
            snap = build_vault_snapshot(ctx, ref_day=today, save_ir=write_notes)
            results["vault_snapshot"] = snap
            steps_log.append({
                "step": "4_vault_snapshot_ir",
                "status": "OK",
                "detail": f"indexed={snap['total_tasks_indexed']} ({snap['state_counts']})",
            })
        except Exception as exc:
            steps_log.append({"step": "4_vault_snapshot_ir", "status": "ERR", "detail": str(exc)})

        try:
            from bricks.finance_task_bridge import run_finance_task_bridge
            fb_res = run_finance_task_bridge(ctx, ref_day=today, write_report=write_notes)
            results["finance_bridge"] = fb_res
            fcl = fb_res["four_class_load"]
            crc = fb_res["closed_receipt_reconciliation"]
            steps_log.append({
                "step": "5_finance_task_bridge",
                "status": "OK" if fb_res["pal_verification"]["passed"] else "WARN",
                "detail": f"planned={fcl['planned_personal_rub']:.0f}р, paid_audit={fcl['already_paid_personal_rub']:.0f}р, reimb={fcl['reimbursable_rub']:.0f}р, чеки={crc['reconciled_count']}/{crc['checked_count']}",
            })
        except Exception as exc:
            steps_log.append({"step": "5_finance_task_bridge", "status": "ERR", "detail": str(exc)})

        try:
            from bricks.harada_sync import auto_sync_harada_from_operator_data
            auto_sync_harada_from_operator_data(cfg, day=today)
            steps_log.append({"step": "6_harada_sync", "status": "OK", "detail": str(today)})
        except Exception as exc:
            steps_log.append({"step": "6_harada_sync", "status": "WARN", "detail": str(exc)})

        try:
            from bricks.goal_cascade_engine import run_cross_level_goal_audit
            gc_res = run_cross_level_goal_audit(cfg, vindex, ref_day=today, write_notes=write_notes)
            results["goal_cascade"] = gc_res
            steps_log.append({
                "step": "7_goal_cascade",
                "status": "OK" if gc_res["pal_verification"]["passed"] else "WARN",
                "detail": f"WIG={gc_res['metrics']['active_wigs_count']}/3, catchball={gc_res['metrics']['catchball_count']}",
            })
        except Exception as exc:
            steps_log.append({"step": "7_goal_cascade", "status": "ERR", "detail": str(exc)})

        try:
            from bricks.operator_intelligence_engine import build_optimal_day_plan
            oi_res = build_optimal_day_plan(cfg, vindex, ref_day=today, write_notes=write_notes)
            cal_snap = _run_operator_auto_calibration(profile, oi_res, today)
            if write_notes:
                save_core_profile(profile)
            results["operator_intel"] = oi_res
            results["calibration_snapshot"] = cal_snap
            steps_log.append({
                "step": "8_operator_intel_and_cal",
                "status": "OK" if oi_res["pal_verification"]["passed"] else "WARN",
                "detail": f"DEI7d={cal_snap['avg_dei_7d']}%, opt_WIP={cal_snap['recommended_daily_mit']}, keystone={cal_snap['keystone_habit']}",
            })
        except Exception as exc:
            steps_log.append({"step": "8_operator_intel_and_cal", "status": "ERR", "detail": str(exc)})

        if sync_reminders and write_notes:
            try:
                from bricks.reminder_engine import export_and_sync_schedule
                evs = export_and_sync_schedule(cfg, vindex, force_push=True)
                steps_log.append({"step": "9_reminder_sync", "status": "OK", "detail": f"events={len(evs)}"})
            except Exception as exc:
                steps_log.append({"step": "9_reminder_sync", "status": "WARN", "detail": str(exc)})

        return {
            "version": "7.1",
            "ref_day": str(today),
            "steps": steps_log,
            "all_core_ok": all(s["status"] in ("OK", "WARN") for s in steps_log),
            "results": results,
        }
    finally:
        _IN_UNIFIED_CYCLE = False


def _extract_dataviewjs_blocks(raw_md: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```dataviewjs\s*\n([\s\S]*?)\n```", raw_md)]


def _run_node_dataviewjs_dry_run(
    js_code: str,
    vault_root: Path,
    page_path: Path,
    ref_day: date,
) -> dict[str, Any]:
    node_bin = shutil.which("node")
    if not node_bin:
        return {"ran": False, "passed": False, "error": "node.exe не найден", "errors": ["node.exe не найден"]}

    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        js_f = tp / "block.js"
        hr_f = tp / "harness.js"
        js_f.write_text(js_code, encoding="utf-8")
        hr_f.write_text(NODE_HARNESS_JS, encoding="utf-8")
        try:
            rel_page = str(page_path.relative_to(vault_root)).replace("\\", "/")
        except Exception:
            rel_page = page_path.name
        env = dict(os.environ)
        env.update({
            "V71_VAULT_ROOT": str(vault_root),
            "V71_PAGE_REL": rel_page,
            "V71_REF_ISO": str(ref_day),
            "V71_JS_FILE": str(js_f),
        })
        proc = subprocess.run([node_bin, str(hr_f)], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=15)
        try:
            parsed = json.loads(proc.stdout or "{}")
        except Exception:
            parsed = {"errors": [proc.stderr.strip() or f"exit={proc.returncode}"]}
        bc = " ".join(parsed.get("paragraphs") or [])
        det = parsed.get("details") or []
        errs = parsed.get("errors") or []
        has_90_70_55 = all(k in bc for k in ("Цели на 90 лет", "Цели на 70 лет", "Цели на 55 лет"))
        has_cascade_panel = any("Каскад целей" in d for d in det)
        passed = (proc.returncode == 0) and (len(errs) == 0) and has_90_70_55 and has_cascade_panel
        return {
            "ran": True,
            "passed": passed,
            "has_90_70_55_breadcrumb": has_90_70_55,
            "cascade_panel_rendered": has_cascade_panel,
            "details_count": len(det),
            "errors": errs,
        }


def test_obsidian_e2e_display(ctx: CoreContext, ref_day: Optional[date] = None) -> dict[str, Any]:
    from bricks.goal_cascade_engine import _find_life_horizon_note

    today = ref_day or date.today()
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    nm_y, nm_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    strat_year = nm_y if (today.month == 12 and today.day >= 20) else today.year

    tpl_path = next(ctx.vault_root.rglob("harada-obsidian-tracker.md"), None) if ctx.vault_root.exists() else None
    cur_m_name = f"План на {MONTHS_RU[today.month]} {today.year}"
    next_m_name = f"План на {MONTHS_RU[nm_m]} {nm_y}"
    week_name = f"неделя с {mon.strftime(ctx.date_format)} по {sun.strftime(ctx.date_format)}"
    year_name = f"План на {strat_year} год"

    stages: list[tuple[str, Optional[Path], dict[str, Any]]] = [
        ("1. Горизонт 90 лет", _find_life_horizon_note(ctx, ctx.vindex, 90), {"need_cascade_block": True}),
        ("2. Горизонт 70 лет", _find_life_horizon_note(ctx, ctx.vindex, 70), {"need_cascade_block": True}),
        ("3. Горизонт 55 лет", _find_life_horizon_note(ctx, ctx.vindex, 55), {"need_cascade_block": True}),
        (f"4. Год ({year_name})", ctx.find_note(year_name), {"need_cascade_block": True, "need_table": True}),
        (f"5a. Текущий месяц ({cur_m_name})", ctx.find_note(cur_m_name), {"must_link_any": [f"[[План на {today.year} год]]", "[[Цели на 55 лет]]"]}),
        (f"5b. Целевой месяц ({next_m_name})", ctx.find_note(next_m_name), {"need_cascade_block": True, "must_link": f"[[План на {nm_y} год]]"}),
        (f"6. Текущая неделя ({week_name})", ctx.find_note(week_name), {"need_cascade_block": True, "must_link_any": [f"[[{cur_m_name}]]", f"[[{next_m_name}]]"]}),
        (f"7a. Текущий день ({today.strftime(ctx.date_format)}.md)", ctx.find_day_note(today), {"need_dvjs_run": True, "need_coach_block": True}),
        ("7b. Шаблон дня (harada-obsidian-tracker.md)", tpl_path, {"need_dvjs_run": True}),
    ]

    checks: list[dict[str, Any]] = []
    passed_cnt = 0

    for label, path, rules in stages:
        if not path or not path.exists():
            checks.append({"stage": label, "file": "НЕ НАЙДЕН", "status": "FAIL", "details": "", "issues": ["файл отсутствует в Vault"]})
            continue
        raw = path.read_text(encoding="utf-8-sig", errors="ignore")
        issues: list[str] = []
        notes: list[str] = []

        fences = len(re.findall(r"^\s*```", raw, flags=re.MULTILINE))
        if fences % 2 != 0:
            issues.append(f"нечетное число code-fence (``` = {fences})")

        c_starts, c_ends = raw.count(CASCADE_START), raw.count(CASCADE_END)
        if c_starts != c_ends:
            issues.append(f"несбалансированные маркеры GOAL_CASCADE ({c_starts}/{c_ends})")
        if c_starts > 1:
            issues.append(f"дубликат блока GOAL_CASCADE ({c_starts} шт.)")
        if rules.get("need_cascade_block"):
            if c_starts == 1:
                m_blk = re.search(re.escape(CASCADE_START) + r"(.*?)" + re.escape(CASCADE_END), raw, flags=re.DOTALL)
                blk_txt = m_blk.group(1) if m_blk else ""
                blk_lines = len([x for x in blk_txt.splitlines() if x.strip()])
                notes.append(f"GOAL_CASCADE OK ({blk_lines} стр.)")
                if rules.get("need_table") and ("| ID |" not in blk_txt or "|---" not in blk_txt):
                    issues.append("невалидная Markdown-таблица динамики | ID |")
            else:
                issues.append("отсутствует блок GOAL_CASCADE")

        if rules.get("must_link"):
            if rules["must_link"] in raw:
                notes.append(f"ссылка {rules['must_link']} OK")
            else:
                issues.append(f"нет ссылки {rules['must_link']}")
        if rules.get("must_link_any"):
            hit = next((lnk for lnk in rules["must_link_any"] if lnk in raw), None)
            if hit:
                notes.append(f"граф ссылок {hit} OK")
            else:
                issues.append(f"нет связи вверх ({' / '.join(rules['must_link_any'])})")

        if rules.get("need_coach_block"):
            if COACH_START in raw or COACH_END in raw:
                issues.append("в заметке остались видимые HTML-теги OPERATOR_COACH_START/END")
            m_plan = re.search(r"^##[ \t]+План дня\b[\s\S]*?(?=^##[ \t]+|\Z)", raw, flags=re.MULTILINE)
            if m_plan:
                co_body = m_plan.group(0)
                if "- - [ ]" in co_body:
                    issues.append("внутри «План дня» обнаружены сломанные чекбоксы `- - [ ]`")
                elif ("- [ ] " not in co_body) and ("- [x] " not in co_body):
                    issues.append("внутри «План дня» отсутствуют кликабельные квадратики `- [ ]`")
                else:
                    notes.append("План дня OK (без HTML-тегов, кликабельные квадратики)")
            else:
                issues.append("секция «## План дня» не найдена")

        if rules.get("need_dvjs_run"):
            dv_blocks = _extract_dataviewjs_blocks(raw)
            if not dv_blocks:
                issues.append("отсутствует блок dataviewjs")
            else:
                js_res = _run_node_dataviewjs_dry_run(dv_blocks[0], ctx.vault_root, path, today)
                if js_res["passed"]:
                    notes.append(f"Node.js DataviewJS DRY-RUN PASS (90->70->55 + панель Каскада: {js_res['details_count']})")
                else:
                    err_s = "; ".join(js_res.get("errors") or []) or f"breadcrumb={js_res.get('has_90_70_55_breadcrumb')}, panel={js_res.get('cascade_panel_rendered')}"
                    issues.append(f"Node.js DataviewJS FAIL: {err_s}")

        st = "PASS" if not issues else "FAIL"
        if st == "PASS":
            passed_cnt += 1
        checks.append({
            "stage": label,
            "file": path.name,
            "status": st,
            "details": "; ".join(notes) if notes else "структура OK",
            "issues": issues,
        })

    return {
        "passed_stages": passed_cnt,
        "total_stages": len(stages),
        "all_passed": (passed_cnt == len(stages)),
        "checks": checks,
    }


def run_clean_empty_vault_product_test(ref_day: Optional[date] = None, pii_tokens: Optional[list[str]] = None) -> dict[str, Any]:
    from bricks.finance_task_bridge import run_finance_task_bridge

    today = ref_day or date.today()
    tokens = pii_tokens if pii_tokens is not None else (load_core_profile().get("pii_lint_guard_tokens") or [])

    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        vroot = tp / "CleanStarterVault"
        ho_tmp = tp / "handoff_tmp"
        ho_tmp.mkdir(parents=True, exist_ok=True)

        prof = build_universal_template_profile("entrepreneur")
        skel = init_empty_vault_skeleton(vroot, ref_day=today, profile=prof)
        dirs = skel["dirs"]

        clean_ctx = CoreContext(
            vault_root=vroot,
            daily_dir=dirs["daily_dir"],
            goals_dir=dirs["goals_dir"],
            handoff_dir=ho_tmp,
            date_format="%d.%m.%Y",
            profile=prof,
            vindex=None,
            finance_index_path=None,
        )

        snap = build_vault_snapshot(clean_ctx, ref_day=today, save_ir=True)
        fb = run_finance_task_bridge(clean_ctx, ref_day=today, write_report=True)
        fcl = fb["four_class_load"]

        year_boundary_ok = True
        if today.month == 12 and today.day >= 20:
            year_boundary_ok = (dirs["goals_dir"] / f"План на {today.year + 1} год.md").exists() and (dirs["goals_dir"] / f"План на январь {today.year + 1}.md").exists()

        core_paths = [BASE_DIR / "bricks" / fn for fn in PORTABLE_CORE_FILES]
        core_lint = run_pii_static_lint(core_paths, tokens)
        vault_lint = run_pii_static_lint(list(vroot.rglob("*.md")) + [ensure_template_profile(ho_tmp)], tokens)
        legacy_lint = run_pii_static_lint([BASE_DIR / "bricks" / fn for fn in LEGACY_BRICKS_AUDIT], tokens)

        pal = PALGuard()
        pal.assert_check("skeleton_created_ok", skel["created_count"] >= 10)
        pal.assert_check("year_boundary_ok", year_boundary_ok)
        pal.assert_check("ir_snapshot_indexed", snap["total_tasks_indexed"] >= 8)
        pal.assert_check("finance_4class_ok", fb["pal_verification"]["passed"] and fcl["planned_personal_rub"] == 1500.0 and fcl["reimbursable_rub"] == 4000.0 and fcl["already_paid_personal_rub"] == 1200.0)
        pal.assert_check("portable_core_pii_zero", core_lint["passed"])
        pal.assert_check("clean_vault_pii_zero", vault_lint["passed"])

        return {
            "passed": pal.passed,
            "pal_checks": pal.checks,
            "created_skeleton_files": skel["created_count"],
            "year_boundary_ok": year_boundary_ok,
            "clean_fin_split": {
                "planned_personal_rub": fcl["planned_personal_rub"],
                "reimbursable_rub": fcl["reimbursable_rub"],
                "already_paid_personal_rub": fcl["already_paid_personal_rub"],
            },
            "portable_core_pii_lint": core_lint,
            "clean_vault_pii_lint": vault_lint,
            "legacy_bricks_pii_debt": {
                "violations_count": legacy_lint["violations_count"],
                "files_scanned": legacy_lint["files_scanned"],
            },
        }


def write_v71_reports(
    cycle_res: dict[str, Any],
    ui_test: dict[str, Any],
    clean_test: dict[str, Any],
    ref_day: Optional[date] = None,
) -> tuple[Path, Path]:
    today = ref_day or date.today()
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)

    md = [
        f"# Итоговый аудит релиза v7.1 (A2+B2+C2+D2+E2 | {datetime.now().strftime('%d.%m.%Y %H:%M')})",
        "",
        "## 1. Единый конвейер Ядра (`unified_core_orchestrator.py` — 1 цикл вместо 5 слоеных хуков)",
        "| Шаг конвейера | Статус | Детали |",
        "|---|---|---|",
    ]
    for st in cycle_res.get("steps") or []:
        md.append(f"| `{st['step']}` | **{st['status']}** | {st['detail']} |")

    md += [
        "",
        f"## 2. 3-слойный E2E-тест отображения в Obsidian ({ui_test['passed_stages']}/{ui_test['total_stages']})",
        "| Этап пирамиды | Файл | Статус | Результат проверки (Граф + Node.js Dry-Run + Гигиена) |",
        "|---|---|---|---|",
    ]
    for ch in ui_test.get("checks") or []:
        ico = "✅ PASS" if ch["status"] == "PASS" else "❌ FAIL"
        info = ch["details"] if ch["status"] == "PASS" else ("ПРОБЛЕМЫ: " + "; ".join(ch["issues"]))
        md.append(f"| {ch['stage']} | `{ch['file']}` | {ico} | {info} |")

    fb = (cycle_res.get("results") or {}).get("finance_bridge") or {}
    fcl = fb.get("four_class_load") or {}
    crc = fb.get("closed_receipt_reconciliation") or {}
    md += [
        "",
        "## 3. Двусторонний SSOT-мост Финансы ↔ Задачи (C2: `finance_meta_index.json` + 4 класса платежей)",
        f"- **PAL-статус моста:** **{'PASS ✅' if (fb.get('pal_verification') or {}).get('passed') else 'FAIL ❌'}**",
        f"- **Предстоящие личные траты (`PLANNED_PERSONAL`):** {fcl.get('planned_personal_count', 0)} шт. на **{fcl.get('planned_personal_rub', 0):,.2f} руб.**".replace(",", " "),
        f"- **Уже оплачено (`ALREADY_PAID_AUDIT`):** {fcl.get('already_paid_audit_count', 0)} шт. ({fcl.get('already_paid_personal_rub', 0):,.2f} руб. личных)".replace(",", " "),
        f"- **Транзитные/возвратные (`REIMBURSABLE`):** {fcl.get('reimbursable_count', 0)} шт. на **{fcl.get('reimbursable_rub', 0):,.2f} руб.** *(исключены из личных трат)*".replace(",", " "),
        f"- **Сверка чеков по закрытым `[x]` задачам дня:** подтверждено **{crc.get('reconciled_count', 0)}/{crc.get('checked_count', 0)}** (требуют проверки чека: {crc.get('missing_count', 0)})",
    ]
    for act in (fb.get("sync_actions") or []):
        md.append(f"- **[{act['priority']} | {act['kind']}]** {act['title']}")

    cal = (cycle_res.get("results") or {}).get("calibration_snapshot") or {}
    md += [
        "",
        "## 4. 14-дневная автокалибровка оператора (D2)",
        f"- **Оптимальный WIP дня (MIT):** **{cal.get('recommended_daily_mit', 3)}** *(DEI 7д = {cal.get('avg_dei_7d', 0)}%, закрываемость 14д = {cal.get('closure_rate_14d_pct', 0)}%, текучка = {cal.get('whirlwind_14d_pct', 0)}%)*",
        f"- **Главная привычка-рычаг:** `{cal.get('keystone_habit') or 'не определена'}` (лифт DEI `{cal.get('keystone_dei_lift', 0):+.1f}%`)",
        f"- **Узкое место #1 (TOC):** {cal.get('primary_bottleneck') or 'нет'}",
        "",
        "## 5. Тест базового продукта [ЯДРО] — Чистый пустой Vault + PII Static Lint Gate",
        f"- **Итоговый статус чистого старта:** **{'PASS ✅' if clean_test['passed'] else 'FAIL ❌'}** (`{clean_test['pal_checks']}`)",
        f"- **Развернуто файлов скелета (вкл. границу года):** {clean_test['created_skeleton_files']} | Граница года OK: `{clean_test['year_boundary_ok']}`",
        f"- **4-классовый тест на новом Vault:** `{clean_test['clean_fin_split']}`",
        f"- **PII Static Lint Gate (переносимый слой [ЯДРА] v7.1 — 4 файла):** **{'PASS (0 утечек) ✅' if clean_test['portable_core_pii_lint']['passed'] else 'FAIL ❌'}**",
        f"- **PII Static Lint Gate (сгенерированный пустой Vault + template.json):** **{'PASS (0 утечек) ✅' if clean_test['clean_vault_pii_lint']['passed'] else 'FAIL ❌'}**",
        f"- **Честный техдолг legacy-кубиков v6.x (запланировано к выносу на Q1 2027):** {clean_test['legacy_bricks_pii_debt']['violations_count']} строк в {clean_test['legacy_bricks_pii_debt']['files_scanned']} старых файлах.",
    ]
    atomic_write_text(V71_AUDIT_MD_PATH, "\n".join(md) + "\n")

    bp = [
        f"# Контур базового продукта «Архитектор [ЯДРО]» v7.1 (A2+B2+C2+D2+E2 | {today.strftime('%d.%m.%Y')})",
        "",
        "## 1. Трехслойная архитектура [ЯДРА]",
        "- **Слой 1 (Сменная конфигурация, JSON):** `handoff/product_core_profile.json` (активный оператор) и `handoff/product_core_profile.template.json` (чистый шаблон с 3 пресетами: `entrepreneur`, `executive_personal`, `expert_freelance`).",
        "- **Слой 2 (Переносимое Ядро v7.1, 0 PII, Dependency Injection):** `bricks/core_domain.py`, `bricks/product_core_config.py`, `bricks/finance_task_bridge.py`, `bricks/unified_core_orchestrator.py`.",
        "- **Слой 3 (Интерфейсы и E2E-контроль):** Obsidian `DataviewJS` (проверен Node.js dry-run), 0-token Telegram-меню, таймер 24/7.",
        "",
        "## 2. Единый атомарный цикл (замена 5 хуков в `completion_sync.py`)",
        "1. `CoreContext` + профиль (`product_core_profile.json`)",
        "2. Протяжка статусов (`ikigai_task_governor`)",
        "3. Хронологическая консолидация (`chrono_sync_engine`)",
        "4. Единый канонический снимок `VaultSnapshot` (`core_ir_ssot.json`)",
        "5. Двусторонний SSOT-мост Финансы ↔ Задачи (`finance_meta_index.json` + 4 класса платежей + сверка `[x]` чеков)",
        "6. Автосинхронизация Харады (`harada_sync`)",
        "7. Backcasting-каскад 90→70→55→Год→Месяц→Неделя (`goal_cascade_engine`)",
        "8. 14-дневная автокалибровка WIP и план дня (`operator_intelligence_engine`)",
        "9. Синхронизация таймера 24/7 (`reminder_engine`)",
    ]
    atomic_write_text(PRODUCT_SPEC_MD_PATH, "\n".join(bp) + "\n")
    return V71_AUDIT_MD_PATH, PRODUCT_SPEC_MD_PATH





# V72B_CLEAN_ORCH_TG: чистый русский текст в Telegram-командах /финзадачи и /ядро без лишних эмодзи и жаргона
def render_finance_task_bridge_telegram(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    from bricks.finance_task_bridge import run_finance_task_bridge
    today = ref_day or date.today()
    ctx = CoreContext.from_legacy(cfg, vindex, profile=load_core_profile(), handoff_dir=HANDOFF_DIR)
    fb = run_finance_task_bridge(ctx, ref_day=today, write_report=False)
    fcl = fb["four_class_load"]
    crc = fb["closed_receipt_reconciliation"]
    rp = fb["reserve_projection"]
    lines = [
        f"Финансы и задачи ({today.strftime('%d.%m.%Y')})",
        f"– Предстоящие личные траты из задач: {fcl['planned_personal_count']} шт. на {fcl['planned_personal_rub']:,.0f} руб.".replace(",", " "),
        f"– Уже оплаченные (на сверке): {fcl['already_paid_audit_count']} шт. ({fcl['already_paid_personal_rub']:,.0f} руб.)".replace(",", " "),
        f"– Возвратные/транзитные суммы: {fcl['reimbursable_count']} шт. на {fcl['reimbursable_rub']:,.0f} руб.".replace(",", " "),
        f"– Сверка чеков по выполненным делам дня: {crc['reconciled_count']} из {crc['checked_count']} в учете",
        f"– Резерв {rp['target_min_rub']:,.0f} руб.: ориентир {rp['months_adjusted_min']} мес.".replace(",", " "),
    ]
    if fb.get("sync_actions"):
        lines.append("\nНа что обратить внимание:")
        for act in fb["sync_actions"][:4]:
            lines.append(f"– {act['title'][:110]}")
    return "\n".join(lines)


def render_core_status_telegram(cfg: Any, vindex: Any, ref_day: Optional[date] = None) -> str:
    today = ref_day or date.today()
    ctx = CoreContext.from_legacy(cfg, vindex, profile=load_core_profile(), handoff_dir=HANDOFF_DIR)
    ui = test_obsidian_e2e_display(ctx, ref_day=today)
    lines = [
        f"Состояние системы ({today.strftime('%d.%m.%Y')})",
        f"– Проверка отображения в Obsidian: {ui['passed_stages']} из {ui['total_stages']}",
    ]
    for ch in ui["checks"]:
        st_ru = "ОК" if ch["status"] == "PASS" else "ОШИБКА"
        lines.append(f"  [{st_ru}] {ch['stage']}")
    lines.append("\nКоманды: /хронология | /каскад | /резервы | /финзадачи | /ядро")
    return "\n".join(lines)

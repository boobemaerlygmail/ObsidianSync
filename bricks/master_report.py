from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.car_maintenance import run_car_maintenance_analysis
from bricks.finance_engine import FIN_LEDGER_PATH, _fmt_rub, _parse_user_registries, _resolve_finance_note_path, compute_finance_analytics
from bricks.sector_audit import REPORT_PATH as SECTOR_REPORT_PATH
from bricks.sector_audit import run_sector_audit
from lego_core import FullVaultIndex, atomic_write_text, load_config

HANDOFF_DIR = BASE_DIR / "handoff"
FSSP_LEDGER_PATH = HANDOFF_DIR / "fssp_ledger.json"
MASTER_REPORT_PATH = HANDOFF_DIR / "master_spheres_report.md"


def build_master_report() -> str:
    cfg = load_config()
    vindex = FullVaultIndex.build(cfg)
    today = date.today()
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")

    # 1. Автомобиль
    car_res = run_car_maintenance_analysis(apply=True, cfg=cfg, vindex=vindex, verbose=True)

    # 2. Секторы задач (режим проверки)
    run_sector_audit(apply=False)
    sector_text = SECTOR_REPORT_PATH.read_text(encoding="utf-8-sig", errors="ignore").strip() if SECTOR_REPORT_PATH.exists() else "– отчет не сформирован"

    # 3. Финансы (из локального реестра без вызова API)
    fin_lines: list[str] = []
    if FIN_LEDGER_PATH.exists():
        try:
            f_data = json.loads(FIN_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            txs = list(f_data.get("transactions") or [])
            fin_note = _resolve_finance_note_path(cfg, vindex)
            fin_raw = fin_note.read_text(encoding="utf-8-sig", errors="ignore") if fin_note.exists() else ""
            _, user_vals = _parse_user_registries(fin_raw)
            an = compute_finance_analytics(txs, user_vals, ref_date=today)
            fin_lines = [
                f"– актуальность реестра: {f_data.get('updated', 'не указана')} (операций: {len(txs)})",
                f"– доходы за {an['year']} год: {_fmt_rub(an['year_inc_tot'])} | расходы: {_fmt_rub(an['year_exp_tot'])} | чистые сбережения: {_fmt_rub(an['year_net_savings'])}",
                f"– правило 50/30/20: база {an['pct_base']}% | гибкие {an['pct_wants']}% | накопления {an['pct_save']}%",
                f"– подушка безопасности (4 мес. / 6 мес.): {_fmt_rub(an['cushion_4m'])} / {_fmt_rub(an['cushion_6m'])}",
                f"– чистые активы (Net Worth): {_fmt_rub(an['net_worth'])} | кредитная нагрузка: {an['credit_load_pct']}%",
            ]
        except Exception as exc:
            fin_lines = [f"– ошибка чтения finance_ledger.json: {exc}"]
    else:
        fin_lines = ["– реестр finance_ledger.json отсутствует (выполните --finance-audit --apply)"]

    # 4. Право и ФССП (из локального реестра без вызова API)
    fssp_lines: list[str] = []
    if FSSP_LEDGER_PATH.exists():
        try:
            fs_data = json.loads(FSSP_LEDGER_PATH.read_text(encoding="utf-8-sig"))
            cases = list(fs_data.get("cases") or [])
            fssp_lines = [
                f"– актуальность реестра: {fs_data.get('updated', 'не указана')} (дел ИП: {len(cases)})",
            ]
            for c in cases[:10]:
                ip_num = c.get("ip_number") or c.get("case_label") or "без номера"
                cred = c.get("creditor") or "не указан"
                amt = c.get("amount_rub") or 0
                st = c.get("status") or "не указан"
                fssp_lines.append(f"  – {ip_num} | взыскатель: {cred} | сумма: {amt} | статус: {st}")
        except Exception as exc:
            fssp_lines = [f"– ошибка чтения fssp_ledger.json: {exc}"]
    else:
        fssp_lines = ["– реестр fssp_ledger.json отсутствует (выполните --fssp-audit --apply)"]

    report_parts = [
        f"# Сводный отчет по всем сферам ObsidianSync ({now_str})",
        "",
        "## 1. Автомобиль (регламент ТО по пробегу)",
        car_res.get("markdown", "").strip(),
        "",
        "## 2. Финансы (из локального реестра)",
        "\n".join(fin_lines),
        "",
        "## 3. Право и ФССП (из локального реестра)",
        "\n".join(fssp_lines),
        "",
        "## 4. Аудит соответствия задач секторам (ПЗГО, Архитектор и др.)",
        sector_text,
    ]
    full_md = "\n".join(report_parts).rstrip() + "\n"
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(MASTER_REPORT_PATH, full_md)
    return full_md


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    md = build_master_report()
    print("\n" + "=" * 60, flush=True)
    print(f"[MASTER_REPORT] Сохранено в: {MASTER_REPORT_PATH}", flush=True)
    print("=" * 60 + "\n", flush=True)
    print(md, flush=True)


if __name__ == "__main__":
    main()
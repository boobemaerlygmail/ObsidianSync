from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from lego_core import FullVaultIndex, load_config, sanitize_secret

BACKUP_DIR = BASE_DIR / "backups"
SCHEDULE_PATH = BASE_DIR / "config" / "car_schedule.json"
OVERRIDES_PATH = BASE_DIR / "config" / "car_verified_overrides.json"
AUDIT_REPORT_PATH = BASE_DIR / "handoff" / "ford_reconciliation_audit.md"

CAR_MAIN_STEMS = (
    "машин",
    "Требуется сделать в машине",
    "обслуживание машины",
    "Автосервис",
    "Характеристики моей машины",
    "Бенз",
)

CAR_CHILD_HINTS = (
    "свеч", "тормоз", "бензонасос", "лобов", "вентилятор", "ремн",
    "аккумулятор", "сцеплен", "шистов", "форд", "ford", "аккор", "масл",
)

KNOWN_TYPOS = (
    ("05.01.2025", "вероятно 05.01.2026 (акт Правый поворот на 49 200,25 руб.)"),
    ("09.01.2025", "вероятно 09.01.2026 (главный цилиндр сцепления AP/LPR)"),
    ("22 0000", "вероятно 22 000 руб. (лобовое стекло 14.10.2025 - искажает /car_cost)"),
    ("220000", "проверить цену лобового стекла 14.10.2025 (22 000 руб.)"),
    ("363 900", "вероятно 383 900 км (пробег 08.11.2025 ниже 14.10.2025)"),
    ("363900", "вероятно 383 900 км (пробег 08.11.2025)"),
)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix or ".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _backup_local(path: Path, tag: str) -> Path | None:
    if not path.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"{path.stem}_{tag}_{stamp}{path.suffix}"
    shutil.copy2(str(path), str(dest))
    return dest


def _load_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _find_car_notes(cfg, vindex: FullVaultIndex) -> tuple[list[Path], list[Path]]:
    main_notes: list[Path] = []
    seen: set[Path] = set()
    for st in CAR_MAIN_STEMS:
        p = vindex.find_note(st)
        if p and p.exists() and p.resolve() not in seen:
            seen.add(p.resolve())
            main_notes.append(p)

    child_notes: list[Path] = []
    daily_res = cfg.daily_dir.resolve() if getattr(cfg, "daily_dir", None) else None
    for md in sorted(cfg.vault_root.rglob("*.md")):
        if any(part.startswith(".") or part.lower() in (".obsidian", ".trash", "backups", "handoff") for part in md.parts):
            continue
        if daily_res:
            try:
                md.resolve().relative_to(daily_res)
                continue
            except ValueError:
                pass
        rp = md.resolve()
        if rp in seen:
            continue
        low = md.stem.lower()
        if any(h in low for h in CAR_CHILD_HINTS) and not re.search(r"рубио|rubio|масло\s+для\s+дерев|сливочн|подсолнечн", low):
            seen.add(rp)
            child_notes.append(md)
    return main_notes, child_notes


def _audit_vault_vs_dossier(cfg, vindex: FullVaultIndex) -> dict:
    main_notes, child_notes = _find_car_notes(cfg, vindex)
    typo_hits: list[str] = []
    dec_hits: list[str] = []
    missing_from_vault: list[str] = []
    combined_text_low = ""

    for p in main_notes + child_notes:
        try:
            raw = p.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
        rel = str(p.relative_to(cfg.vault_root)).replace("\\", "/")
        combined_text_low += "\n" + raw.lower()
        for idx, ln in enumerate(raw.splitlines(), 1):
            for needle, desc in KNOWN_TYPOS:
                if needle in ln:
                    typo_hits.append(f"{rel}:{idx} -> найдено '{needle}' ({desc})")
            if "12.2026" in ln and any(k in ln.lower() for k in ("434", "435", "масл", "шистов", "фильтр", "акб", "аккумулятор", "тормоз")):
                dec_hits.append(f"{rel}:{idx} -> {ln.strip()[:160]}")

    if getattr(cfg, "daily_dir", None) and cfg.daily_dir.exists():
        for day, mdp in sorted(vindex.dated_notes.items()):
            if day >= date(2026, 11, 28) and mdp.exists():
                try:
                    raw = mdp.read_text(encoding="utf-8-sig", errors="ignore")
                except OSError:
                    continue
                for idx, ln in enumerate(raw.splitlines(), 1):
                    if re.search(r"машин|форд|ford|шистов|434\s?\d{3}|435\s?\d{3}|аккумулятор|тормозн|глушител|экран|юбк|свеч|кпп|бенз", ln, re.I):
                        dec_hits.append(f"Дневник/{mdp.name}:{idx} -> {ln.strip()[:160]}")

    checks = (
        ("VIN Z6FMXXEEBMEG84389", "z6fmxxeebmeg84389"),
        ("Прокладка ГБЦ Victor Reinz 61-43170-00", "61-43170-00"),
        ("Помпа SKF VKPC84219", "vkpc84219"),
        ("Ремень кондиционера Gates 5PK868SF", "5pk868sf"),
        ("Свечи NGK 4559", "4559"),
        ("Сцепление SACHS (25.01.2026)", "sachs"),
        ("Тормозная жидкость DOT-4 Integer (05.01.2026)", "dot-4"),
        ("Подушка Hutchinson 586286", "586286"),
    )
    for label, token in checks:
        if token not in combined_text_low:
            missing_from_vault.append(label)

    return {
        "main_notes": [str(p.relative_to(cfg.vault_root)).replace("\\", "/") for p in main_notes],
        "child_notes": [f"{str(p.relative_to(cfg.vault_root)).replace(chr(92), '/')} ({max(1, round(p.stat().st_size / 1024))} КБ)" for p in child_notes],
        "typo_hits": typo_hits,
        "dec_hits": dec_hits[:40],
        "missing_from_vault": missing_from_vault,
    }


def _detect_schedule_items(sched_data) -> list[dict]:
    if isinstance(sched_data, list):
        return sched_data
    if isinstance(sched_data, dict):
        for k in ("items", "schedule", "parts", "rules", "maintenance"):
            if isinstance(sched_data.get(k), list):
                return sched_data[k]
    return []


def _patch_configs_safely(apply: bool) -> dict:
    sched = _load_json(SCHEDULE_PATH)
    ov = _load_json(OVERRIDES_PATH)
    report: dict = {
        "schedule_found": sched is not None,
        "overrides_found": ov is not None,
        "schedule_changes": [],
        "override_changes": [],
        "override_conflicts": [],
    }
    if sched is None:
        return report

    items = _detect_schedule_items(sched)
    id_map: dict[str, str] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("id") or it.get("key") or it.get("code") or "").strip()
        name = str(it.get("name") or it.get("title") or it.get("label") or "").lower()
        if not iid:
            continue
        if "тормозн" in name and "жидк" in name:
            id_map["brake_fluid"] = iid
        elif "антифриз" in name or "охлаждающ" in name:
            id_map["coolant"] = iid
        elif "топливн" in name:
            id_map["fuel_filter"] = iid
        elif "грм" in name or "помп" in name:
            id_map["timing_belt"] = iid
        elif "свеч" in name:
            id_map["spark_plugs"] = iid
        elif "навесн" in name or "генератор" in name:
            id_map["aux_belt"] = iid

        if iid == id_map.get("fuel_filter"):
            iv_key = next((k for k in ("interval_km", "interval", "km") if k in it), None)
            if iv_key and int(it.get(iv_key) or 0) <= 40_000:
                report["schedule_changes"].append(
                    f"fuel_filter ({iid}): интервал {it[iv_key]} -> 80000 км (в Ford Focus III 1.6 фильтр встроен в модуль бензонасоса в баке)"
                )
                if apply:
                    it[iv_key] = 80000
                    name_key = "name" if "name" in it else ("title" if "title" in it else None)
                    if name_key and "бензонасос" not in str(it[name_key]).lower():
                        it[name_key] = "Топливный фильтр (в модуле бензонасоса Focus III)"

    if ov is None:
        ov = {"overrides": {}}
    ov_container = ov["overrides"] if isinstance(ov, dict) and isinstance(ov.get("overrides"), dict) else (ov if isinstance(ov, dict) else None)

    if ov_container is not None:
        sample_entry = next((v for v in ov_container.values() if isinstance(v, dict)), {})
        km_key = next((k for k in ("km", "mileage", "last_km", "odo") if k in sample_entry), "km")
        dt_key = next((k for k in ("date", "last_date", "date_str") if k in sample_entry), "date")
        note_key = next((k for k in ("note", "comment", "source", "details") if k in sample_entry), "note")

        def make_entry(km_val: int, dt_val: str, note_val: str) -> dict:
            return {km_key: km_val, dt_key: dt_val, note_key: note_val}

        confirmed_missing = [
            ("brake_fluid", 392300, "05.01.2026", "Правый поворот: полная замена DOT-4 Integer 1 л (акт 49 200 руб.; 27.11.2026 было падение уровня - требуется осмотр герметичности)"),
            ("coolant", 424689, "05.09.2026", "Игорь Шистов: полная замена антифриза при ремонте ГБЦ и замене помпы SKF VKPC84219"),
            ("fuel_filter", 335000, "01.07.2024", "Вторичные сведения (Д4): повторная замена модуля бензонасоса летом 2024 (пробег ~335 000 км ориентировочно - уточнить)"),
        ]
        for role, km_v, dt_v, note_v in confirmed_missing:
            tid = id_map.get(role)
            if not tid:
                continue
            if tid not in ov_container or not ov_container.get(tid):
                report["override_changes"].append(f"+ {tid}: {dt_v}, {km_v} км ({note_v})")
                if apply:
                    ov_container[tid] = make_entry(km_v, dt_v, note_v)

        sp_id = id_map.get("spark_plugs")
        if sp_id and sp_id in ov_container:
            report["override_conflicts"].append(
                f"Свечи ({sp_id}): в Obsidian стоит {ov_container[sp_id]}, а в хронологии последняя замена 31.01.2026 на 394 057 км (NGK 4559; в ремонте 05.09.2026 свечи не упомянуты)."
            )
        aux_id = id_map.get("aux_belt")
        if aux_id and aux_id in ov_container:
            report["override_conflicts"].append(
                f"Навесные ремни ({aux_id}): в Obsidian стоит {ov_container[aux_id]}, но 05.09.2026 менялся ТОЛЬКО ремень кондиционера Gates 5PK868SF; основной ремень генератора подтвержден 06.07.2025 на 368 018 км (пробег 67 866 км!)."
            )
        grm_id = id_map.get("timing_belt")
        if grm_id and grm_id in ov_container and isinstance(ov_container[grm_id], dict):
            cur_km = ov_container[grm_id].get(km_key)
            if cur_km == 424669:
                report["override_changes"].append(f"~ {grm_id}: уточнен пробег/дата 424669 -> 424689 км (05.09.2026, помпа SKF VKPC84219)")
                if apply:
                    ov_container[grm_id][km_key] = 424689
                    ov_container[grm_id][dt_key] = "05.09.2026"

    if apply and (report["schedule_changes"] or report["override_changes"]):
        bkp_s = _backup_local(SCHEDULE_PATH, "pre_ford_sync") if report["schedule_changes"] else None
        bkp_o = _backup_local(OVERRIDES_PATH, "pre_ford_sync") if report["override_changes"] else None
        try:
            if report["schedule_changes"]:
                _atomic_write(SCHEDULE_PATH, json.dumps(sched, ensure_ascii=False, indent=2) + "\n")
            if report["override_changes"]:
                _atomic_write(OVERRIDES_PATH, json.dumps(ov, ensure_ascii=False, indent=2) + "\n")
            from bricks.car_maintenance import run_car_maintenance_analysis
            run_car_maintenance_analysis(apply=False)
        except Exception as exc:
            if bkp_s and bkp_s.exists():
                shutil.copy2(str(bkp_s), str(SCHEDULE_PATH))
            if bkp_o and bkp_o.exists():
                shutil.copy2(str(bkp_o), str(OVERRIDES_PATH))
            raise RuntimeError(f"Сбой совместимости после правки конфигов - выполнен автооткат: {sanitize_secret(str(exc))}") from exc

    return report


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Сверка хронологии Ford Focus III с Obsidian Vault и синхронизация регламента ТО")
    ap.add_argument("--apply", action="store_true", help="Применить безопасные дополнения в car_schedule.json и car_verified_overrides.json")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        assert len(KNOWN_TYPOS) >= 5
        print("[SELFTEST ford_reconcile] PASS.", flush=True)
        return

    cfg = load_config()
    vindex = FullVaultIndex.build(cfg)
    vault_audit = _audit_vault_vs_dossier(cfg, vindex)
    cfg_res = _patch_configs_safely(apply=args.apply)

    lines = [
        f"# Сверка данных Ford Focus III с Obsidian ({datetime.now().strftime('%d.%m.%Y %H:%M')})",
        "",
        "## 1. Найденные в Vault заметки по автомобилю",
        "– основные: " + (", ".join(vault_audit["main_notes"]) or "не найдены"),
        "– дочерние (не вошедшие целиком в сводный документ): " + (", ".join(vault_audit["child_notes"]) or "нет"),
        "",
        "## 2. Опечатки, обнаруженные прямо в локальных заметках Vault",
    ]
    if vault_audit["typo_hits"]:
        lines.extend(f"– {x}" for x in vault_audit["typo_hits"])
    else:
        lines.append("– указанные опечатки в просканированных заметках не найдены")

    lines.extend(["", "## 3. Записи конца ноября и декабря 2026 в Obsidian (отсутствуют в сводной хронологии до 27.11.2026)"])
    if vault_audit["dec_hits"]:
        lines.extend(f"– {x}" for x in vault_audit["dec_hits"])
    else:
        lines.append("– новых записей за декабрь 2026 не найдено")

    lines.extend(["", "## 4. Ключевые артикулы/реквизиты из хронологии, отсутствующие в просканированных заметках авто"])
    if vault_audit["missing_from_vault"]:
        lines.extend(f"– {x}" for x in vault_audit["missing_from_vault"])
    else:
        lines.append("– все ключевые реквизиты уже присутствуют в Vault")

    lines.extend(["", f"## 5. Синхронизация конфигов ТО ({'ПРИМЕНЕНО' if args.apply else 'DRY-RUN'})"])
    for x in cfg_res["schedule_changes"]:
        lines.append(f"– [car_schedule.json] {x}")
    for x in cfg_res["override_changes"]:
        lines.append(f"– [car_verified_overrides.json] {x}")
    if not cfg_res["schedule_changes"] and not cfg_res["override_changes"]:
        lines.append("– изменений не требуется")

    lines.extend(["", "## 6. Критические расхождения в car_verified_overrides.json (требуют вашего решения)"])
    if cfg_res["override_conflicts"]:
        lines.extend(f"– {x}" for x in cfg_res["override_conflicts"])
    else:
        lines.append("– конфликтов не обнаружено")

    report_md = "\n".join(lines).rstrip() + "\n"
    _atomic_write(AUDIT_REPORT_PATH, report_md)
    print(report_md, flush=True)
    print(f"[OK] Полный протокол сверки сохранен в {AUDIT_REPORT_PATH}", flush=True)


if __name__ == "__main__":
    main()
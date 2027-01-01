from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from bricks.car_maintenance import (
    SCHEDULE_PATH,
    _FileLock,
    _extract_car_records_and_mileage,
    _resolve_mileage_for_date,
)
from lego_core import FullVaultIndex, WIKILINK_RE, atomic_write_text, load_config

AUDIT_OUT = BASE_DIR / "handoff" / "car_parts_audit.md"
LOCK_PATH = BASE_DIR / "handoff" / ".car_parts_verifier.lock"

PART_BROAD_RE = {
    "engine_oil": re.compile(r"масл\w*\s+(?:в\s+двиг|мотор|двс|и\s+фильтр)|замен\w*\s+масл|маслян\w*\s+фильтр", re.IGNORECASE),
    "air_cabin_filters": re.compile(r"воздушн\w*\s+фильтр|салонн\w*\s+фильтр|всех\s+фильтр|фильтр\w*\s+салон", re.IGNORECASE),
    "spark_plugs": re.compile(r"свеч\w*", re.IGNORECASE),
    "accessory_belts": re.compile(r"навесн\w*\s+рем|приводн\w*\s+рем|ремен\w*\s+генерат", re.IGNORECASE),
    "timing_belt": re.compile(r"\bгрм\b|помп\w*|клапан\w*", re.IGNORECASE),
    "fuel_filter": re.compile(r"топливн\w*\s+фильтр|бензонасос\w*", re.IGNORECASE),
    "brake_fluid": re.compile(r"тормозн\w*\s+жидкост|прокачк\w*\s+тормоз", re.IGNORECASE),
    "gearbox_oil": re.compile(r"кпп|акпп|мкпп|коробк\w*\s+передач|трансмиссион", re.IGNORECASE),
    "antifreeze": re.compile(r"антифриз\w*|охлаждающ\w*\s+жидкост", re.IGNORECASE),
}


def run_parts_verification() -> str:
    with _FileLock(LOCK_PATH):
        cfg = load_config()
        vindex = FullVaultIndex.build(cfg)
        sched = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8-sig"))
        items = list(sched.get("items") or [])
        records, mileage_by_date = _extract_car_records_and_mileage(cfg, vindex)

        now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
        lines = [
            f"# Полный аудит истории замен по каждой детали ({now_str})",
            "– проверка всех упоминаний за 2025-2026 годы для верификации дат и пробегов",
            "",
            "## 1. Все записи по ремонту автомобиля в сентябре 2026 (клапаны / Шистов / свечи / ремни)",
        ]

        sept_hits = []
        for src, dt, line_km, text in records:
            if dt and dt.year == 2026 and dt.month == 9:
                eff_km, approx = _resolve_mileage_for_date(dt, line_km, mileage_by_date)
                sept_hits.append((dt, eff_km, approx, src, text))
        sept_hits.sort(key=lambda x: x[0], reverse=True)
        if sept_hits:
            for dt, km, approx, src, text in sept_hits[:25]:
                km_s = f"{'~' if approx else ''}{km} км" if km else "пробег не указан"
                lines.append(f"– {dt.strftime('%d.%m.%Y')} | {km_s} | [[{src}]]: {text[:160]}")
        else:
            lines.append("– записей за сентябрь 2026 не найдено")

        lines.append("")
        lines.append("## 2. Детальный разбор по каждому узлу регламента")

        for item in items:
            pid = item["id"]
            title = item["title"]
            rx = PART_BROAD_RE.get(pid)
            lines.append(f"### {title} ({pid})")
            hits = []
            for src, dt, line_km, text in records:
                if not dt or dt.year < 2025:
                    continue
                plain = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
                if rx and rx.search(plain):
                    eff_km, approx = _resolve_mileage_for_date(dt, line_km, mileage_by_date)
                    hits.append((dt, eff_km, approx, src, text))
            hits.sort(key=lambda x: x[0], reverse=True)
            if hits:
                for dt, km, approx, src, text in hits[:8]:
                    km_s = f"{'~' if approx else ''}{km} км" if km else "пробег не указан"
                    lines.append(f"– {dt.strftime('%d.%m.%Y')} | {km_s} | [[{src}]]: {text[:150]}")
            else:
                lines.append("– упоминаний за 2025-2026 годы не найдено")
            lines.append("")

        md = "\n".join(lines).rstrip() + "\n"
        AUDIT_OUT.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(AUDIT_OUT, md)
        return md


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    md = run_parts_verification()
    print(f"[CAR_PARTS_AUDIT] Полный протокол сохранен в: {AUDIT_OUT}", flush=True)
    print(md[:3500], flush=True)


if __name__ == "__main__":
    main()
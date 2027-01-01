from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

# ==============================================================================
# STORAGE_PATHS v1.1 (0-PII единый реестр рабочих и временных хранилищ)
# - config/  : статические настройки и чистые шаблоны
# - handoff/ : ТОЛЬКО рабочие файлы времени выполнения (SQLite, профили, состояния, реестры)
# - _tmp/    : ВСЕ временные и одноразовые файлы (audits, previews, backups, staging)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = BASE_DIR / "config"
RUNTIME_DIR = BASE_DIR / "handoff"

TMP_DIR = BASE_DIR / "_tmp"
TMP_AUDITS_DIR = TMP_DIR / "audits"
TMP_PREVIEWS_DIR = TMP_DIR / "previews"
TMP_BACKUPS_DIR = TMP_DIR / "backups"
TMP_STAGING_DIR = TMP_DIR / "staging"

EPHEMERAL_DIR_RE = re.compile(r"^(?:_.*_backups|.*_preview)$", flags=re.IGNORECASE)
EPHEMERAL_FILE_RE = re.compile(
    r"^(?:(?:STAGE|WAVE|PRO_AUDIT|DUPLICATES_FULL_AUDIT|STEP_[A-Z0-9]+_).*\.md|.*_(?:INSPECT|BUNDLE)\.md)$",
    flags=re.IGNORECASE,
)
LEGACY_ONE_OFF_FILES = {
    "dead_code_map.md",
    "vault_forensics_readonly.md",
    "product_core_blueprint_v71.md",
    "v61_goal_cascade_v4_audit.md",
    "v71_unified_core_and_e2e_audit.md",
    "v74_stage2_rhythm_report.md",
    "house_all_data_export.md",
    "ford_reconciliation_audit.md",
}


def ensure_storage_layout(project_root: Path = BASE_DIR) -> dict[str, Path]:
    tmp_root = Path(project_root) / "_tmp"
    dirs = {
        "tmp": tmp_root,
        "audits": tmp_root / "audits",
        "previews": tmp_root / "previews",
        "backups": tmp_root / "backups",
        "staging": tmp_root / "staging",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def make_backup_dir(tag: str, project_root: Path = BASE_DIR) -> Path:
    ensure_storage_layout(project_root)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", (tag or "patch").strip()).strip("_") or "patch"
    out = Path(project_root) / "_tmp" / "backups" / f"{safe_tag}_{ts}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def check_storage_hygiene(project_root: Path = BASE_DIR) -> list[str]:
    """Проверяет, что временные папки, разовые дампы и устаревшие отчёты не смешаны с рабочими файлами."""
    proj = Path(project_root)
    violations: list[str] = []

    for scan_dir, label in ((proj / "handoff", "handoff"), (proj, "root"), (proj / "config", "config")):
        if not scan_dir.exists():
            continue
        for entry in sorted(scan_dir.iterdir()):
            name = entry.name
            if entry.is_dir():
                if EPHEMERAL_DIR_RE.match(name):
                    violations.append(f"{label}/{name}/")
            elif entry.is_file():
                if EPHEMERAL_FILE_RE.match(name) or (label == "handoff" and name.lower() in LEGACY_ONE_OFF_FILES):
                    violations.append(f"{label}/{name}")
    return violations
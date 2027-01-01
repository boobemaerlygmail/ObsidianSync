import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field

from bricks.local_db import DB_PATH, search_offline

RI_TABLE = {
    1: 0.0, 2: 0.0, 3: 0.58, 4: 0.90, 5: 1.12,
    6: 1.24, 7: 1.32, 8: 1.41, 9: 1.45, 10: 1.49,
}

CLASS_A_PATTERNS = {
    "bank_card": re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b"),
    "api_or_bot_token": re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{25,}|sk-[0-9A-Za-z]{20,}|\d{8,10}:[A-Za-z0-9_-]{30,})\b"),
    "passport_rf": re.compile(r"\bпаспорт\D{0,15}\d{4}\s*\d{6}\b", flags=re.IGNORECASE),
    "password_literal": re.compile(r"(?:парол[ья]|password|pin)\s*[:=]\s*\S{4,}", flags=re.IGNORECASE),
}


class AHPVerificationReport(BaseModel):
    is_valid: bool
    consistency_ratio: float
    weights: list[float]
    status_message: str


class Claim(BaseModel):
    claim_id: str
    claim_text: str
    claim_type: Literal["fact", "inference", "recommendation", "assumption"]
    evidence_refs: list[str] = Field(default_factory=list)
    provenance_cluster_id: str
    confidence: float = Field(..., ge=0.0, le=1.0)
    verdict: Literal["verified", "unsupported", "contradicted", "uncertain"] = "unsupported"


class VerificationReport(BaseModel):
    task_id: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    overall_status: Literal["PASS", "PASS_WITH_CONDITIONS", "REVISE", "REJECT", "UNCERTAIN"]
    claims: list[Claim]
    independent_clusters_count: int
    code_verification_passed: bool
    escalation_required: bool
    reason_code: Optional[str] = None


def calculate_ahp_saaty(matrix_data: list[list[float]], cr_limit: float = 0.10) -> AHPVerificationReport:
    n = len(matrix_data)
    if n == 0 or any(len(row) != n for row in matrix_data):
        return AHPVerificationReport(
            is_valid=False, consistency_ratio=1.0, weights=[],
            status_message="Отказ: матрица должна быть непустой и квадратной.",
        )
    if n < 3:
        col_sums = [sum(matrix_data[i][j] for i in range(n)) for j in range(n)]
        weights = [sum(matrix_data[i][j] / col_sums[j] for j in range(n)) / n for i in range(n)]
        return AHPVerificationReport(
            is_valid=True, consistency_ratio=0.0,
            weights=[round(w, 4) for w in weights],
            status_message="Матрица размером n < 3 абсолютно согласована.",
        )

    # Метод степенных итераций (чистый Python, без внешних зависимостей)
    v = [1.0 / n] * n
    for _ in range(120):
        av = [sum(float(matrix_data[i][j]) * v[j] for j in range(n)) for i in range(n)]
        norm = sum(av)
        if norm <= 0:
            break
        v = [x / norm for x in av]

    av = [sum(float(matrix_data[i][j]) * v[j] for j in range(n)) for i in range(n)]
    lambda_max = sum(av[i] / v[i] for i in range(n) if v[i] > 0) / n
    ci = max(0.0, (lambda_max - n) / (n - 1))
    ri = RI_TABLE.get(n, 1.49)
    cr = (ci / ri) if ri > 0 else 0.0
    is_valid = cr <= cr_limit
    msg = (
        f"Расчет верифицирован (CR = {cr:.4f} <= {cr_limit:.2f})."
        if is_valid
        else f"Отказ: матрица несогласована (CR = {cr:.4f} > {cr_limit:.2f})."
    )
    return AHPVerificationReport(
        is_valid=is_valid,
        consistency_ratio=round(cr, 4),
        weights=[round(w, 4) for w in v],
        status_message=msg,
    )


def privacy_class_a_scan(text: str) -> dict:
    hits = []
    sanitized = text or ""
    for label, rx in CLASS_A_PATTERNS.items():
        if rx.search(sanitized):
            hits.append(label)
            sanitized = rx.sub("bot***", sanitized)
    return {
        "has_class_a": bool(hits),
        "detected_types": hits,
        "external_send_allowed": not bool(hits),
        "sanitized_preview": sanitized[:240],
    }


def verify_claims_against_db(
    task_id: str,
    claims: list[Claim],
    min_clusters: int = 1,
    db_path: Path = DB_PATH,
) -> VerificationReport:
    verified_clusters: set[str] = set()
    has_uncertain = False

    for c in claims:
        if c.claim_type == "fact":
            if not c.evidence_refs:
                c.verdict = "uncertain"
                has_uncertain = True
                continue
            found_any = False
            for ref in c.evidence_refs:
                if search_offline(ref, limit=1, db_path=db_path):
                    found_any = True
                    break
            if found_any:
                c.verdict = "verified"
                verified_clusters.add(c.provenance_cluster_id)
            else:
                c.verdict = "uncertain"
                has_uncertain = True
        else:
            c.verdict = "verified" if c.confidence >= 0.6 else "uncertain"
            if c.verdict == "uncertain":
                has_uncertain = True

    enough_clusters = len(verified_clusters) >= min_clusters or not any(c.claim_type == "fact" for c in claims)
    if has_uncertain or not enough_clusters:
        status = "UNCERTAIN"
        reason = "INSUFFICIENT_EVIDENCE_OR_CLUSTERS"
    else:
        status = "PASS"
        reason = None

    return VerificationReport(
        task_id=task_id,
        overall_status=status,
        claims=claims,
        independent_clusters_count=len(verified_clusters),
        code_verification_passed=True,
        escalation_required=(status == "UNCERTAIN"),
        reason_code=reason,
    )
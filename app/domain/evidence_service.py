"""Persistence and officer lists for evidence verification (Ext 4).

The code verdict decides the bucket and the plain-text summary.  Nothing here
changes complaint state automatically.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.db.models import Complaint, EvidenceItem, ReviewItem
from app.domain.evidence import (
    EvidenceAssessment,
    EvidenceError,
    Flag,
    Verdict,
    assess,
    assess_single,
    summary_for,
)

BUCKETS: dict[Verdict, str] = {
    Verdict.PLAUSIBLE: "matched",
    Verdict.NEEDS_REVIEW: "suspicious",
    Verdict.INSUFFICIENT_EVIDENCE: "uncertain",
}


def bucket_for(verdict: str) -> str:
    return BUCKETS[Verdict(verdict)]


def _flags_payload(flags: list[Flag] | tuple[Flag, ...]) -> list[dict[str, object]]:
    return [{"code": f.code, "severity": f.severity, "detail": f.detail} for f in flags]


async def record_single(
    db: AsyncSession, complaint: Complaint, raw: bytes, *, actor_id: str | None
) -> EvidenceItem:
    """Validate and store one standalone upload (no model call)."""
    verdict, flags, report = assess_single(raw)
    item = EvidenceItem(
        evidence_id=new_ulid(),
        complaint_id=complaint.complaint_id,
        role="single",
        sha256=report.sha256,
        phash=f"{report.phash:016x}",
        width=report.width,
        height=report.height,
        captured_at=report.captured_at,
        verdict=verdict.value,
        flags_json=_flags_payload(flags),
        vision_json=None,
        sealed=0,
        created_by=actor_id,
    )
    db.add(item)
    return item


async def record_comparison(
    db: AsyncSession,
    complaint: Complaint,
    before_raw: bytes,
    after_raw: bytes,
    *,
    actor_id: str | None,
) -> tuple[EvidenceAssessment, Verdict, EvidenceItem, EvidenceItem]:
    """Run the deterministic checks on a before/after pair and store both rows."""
    assessment = assess(before_raw, after_raw)
    sealed = bool(complaint.sensitive or complaint.identity_hidden)
    if assessment.before is None or assessment.after is None:
        raise EvidenceError("comparison did not produce both image reports")

    verdict = assessment.verdict
    flags = _flags_payload(assessment.flags)
    items: list[EvidenceItem] = []
    for role, report in (("before", assessment.before), ("after", assessment.after)):
        item = EvidenceItem(
            evidence_id=new_ulid(),
            complaint_id=complaint.complaint_id,
            role=role,
            sha256=report.sha256,
            phash=f"{report.phash:016x}",
            width=report.width,
            height=report.height,
            captured_at=report.captured_at,
            verdict=verdict.value,
            flags_json=flags,
            vision_json=None,
            sealed=int(sealed),
            created_by=actor_id,
        )
        db.add(item)
        items.append(item)
    return assessment, verdict, items[0], items[1]


async def ensure_review_item(
    db: AsyncSession, complaint_id: str, evidence_id: str, verdict: Verdict, detail: str
) -> str | None:
    """Open one review item per complaint for evidence matters (idempotent)."""
    if verdict is not Verdict.NEEDS_REVIEW:
        return None
    existing = await db.scalar(
        select(ReviewItem.review_id).where(
            ReviewItem.complaint_id == complaint_id,
            ReviewItem.rule == "evidence_needs_review",
            ReviewItem.status == "open",
        )
    )
    if existing:
        return existing
    review_id = new_ulid()
    db.add(
        ReviewItem(
            review_id=review_id,
            complaint_id=complaint_id,
            rule="evidence_needs_review",
            suggestion_json={"detail": detail, "evidence_id": evidence_id},
            confidence_label="low",
            evidence_json={"verdict": verdict.value},
            status="open",
        )
    )
    return review_id


async def list_evidence(
    db: AsyncSession, complaint_id: str, *, limit: int = 40
) -> dict[str, list[dict[str, Any]]]:
    """Officer view: matched / suspicious / uncertain for one complaint."""
    rows = (
        await db.scalars(
            select(EvidenceItem)
            .where(EvidenceItem.complaint_id == complaint_id)
            .order_by(EvidenceItem.created_at.desc())
            .limit(limit)
        )
    ).all()
    lists: dict[str, list[dict[str, Any]]] = {"matched": [], "suspicious": [], "uncertain": []}
    for item in rows:
        stored_flags = item.flags_json or []
        flags = [
            Flag(
                code=str(entry.get("code", "")),
                severity=str(entry.get("severity", "review")),  # type: ignore[arg-type]
                detail=str(entry.get("detail", "")),
            )
            for entry in stored_flags
        ]
        lists[bucket_for(item.verdict)].append(
            {
                "evidence_id": item.evidence_id,
                "role": item.role,
                "verdict": item.verdict,
                "summary": summary_for(Verdict(item.verdict), flags),
                "flags": stored_flags,
                "sealed": bool(item.sealed),
                "decision": item.decision,
                "captured_at": item.captured_at.isoformat() if item.captured_at else None,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
        )
    return lists


async def decide_evidence(
    db: AsyncSession, item: EvidenceItem, *, decision: str, actor_id: str
) -> EvidenceItem:
    """An officer accepts or rejects the evidence.  Nothing else changes."""
    item.decision = decision
    item.decided_by = actor_id
    item.decided_at = datetime.now(UTC)
    return item

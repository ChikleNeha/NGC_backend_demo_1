"""Ext 4 evidence tests: deterministic forensic checks and plain-text verdicts."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO

import numpy as np
import pytest
from PIL import Image, ImageFilter

from app.config import Settings
from app.domain import evidence
from app.domain.evidence import (
    EvidenceError,
    Flag,
    Verdict,
    analyze_image,
    assess,
    assess_single,
    crop_match,
    phash_similarity,
    summary_for,
    verdict_for,
)


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests independent of a local .env file (CI has none)."""
    monkeypatch.setattr(evidence, "get_settings", lambda: Settings.model_construct())


def _textured(seed: int = 1, size: tuple[int, int] = (320, 240)) -> bytes:
    rng = np.random.default_rng(seed)
    height, width = size[1], size[0]
    blocks = rng.choice(np.array([0, 255], dtype=np.uint8), (height // 16, width // 16, 3))
    arr = np.repeat(np.repeat(blocks, 16, axis=0), 16, axis=1)[:height, :width]
    img = Image.fromarray(arr)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_with_time(raw: bytes, stamp: str) -> bytes:
    img = Image.open(BytesIO(raw)).convert("RGB")
    exif = Image.Exif()
    exif[36867] = stamp  # DateTimeOriginal
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92, exif=exif)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Hashing and perceptual matching
# ---------------------------------------------------------------------------


def test_identical_image_has_same_hash_and_phash() -> None:
    raw = _textured(1)
    a = analyze_image(raw)
    b = analyze_image(raw)
    assert a.sha256 == b.sha256
    assert a.phash == b.phash
    assert phash_similarity(a.phash, b.phash) == 1.0


def test_resized_copy_is_a_near_duplicate() -> None:
    raw_a = _textured(2, (320, 240))
    img = Image.open(BytesIO(raw_a)).resize((160, 120))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=70)
    raw_b = buf.getvalue()
    assert analyze_image(raw_a).sha256 != analyze_image(raw_b).sha256
    assert phash_similarity(analyze_image(raw_a).phash, analyze_image(raw_b).phash) >= 0.8


def test_cropped_copy_is_detected() -> None:
    raw = _textured(3, (360, 300))
    crop = Image.open(BytesIO(raw)).crop((40, 40, 260, 240))
    match = crop_match(crop, Image.open(BytesIO(raw)), "ev-1")
    assert match.is_reuse
    assert match.inliers >= 20


def test_unrelated_images_are_not_a_crop_match() -> None:
    match = crop_match(Image.open(BytesIO(_textured(4))), Image.open(BytesIO(_textured(5))), "ev-2")
    assert not match.is_reuse


# ---------------------------------------------------------------------------
# Quality and reuse checks
# ---------------------------------------------------------------------------


def test_blurry_photo_is_insufficient() -> None:
    img = Image.open(BytesIO(_textured(6))).filter(ImageFilter.GaussianBlur(12))
    buf = BytesIO()
    img.save(buf, format="PNG")
    verdict, flags, _ = assess_single(buf.getvalue())
    assert verdict is Verdict.INSUFFICIENT_EVIDENCE
    assert "image_blurry" in [f.code for f in flags]


def test_cropped_before_reused_as_after_is_flagged() -> None:
    before = _textured(22, (320, 240))
    crop = Image.open(BytesIO(before)).crop((20, 20, 260, 200))
    buf = BytesIO()
    crop.save(buf, format="JPEG", quality=92)
    result = assess(before, buf.getvalue())
    assert result.verdict is Verdict.NEEDS_REVIEW
    assert "cropped_reuse" in result.codes()


def test_bucket_mapping() -> None:
    from app.domain.evidence_service import bucket_for

    assert bucket_for("PLAUSIBLE") == "matched"
    assert bucket_for("NEEDS_REVIEW") == "suspicious"
    assert bucket_for("INSUFFICIENT_EVIDENCE") == "uncertain"


def test_unreadable_bytes_are_rejected() -> None:
    with pytest.raises(EvidenceError):
        analyze_image(b"not an image")


def test_exact_reuse_of_after_photo_is_flagged() -> None:
    before = _textured(7)
    after = _textured(8)
    known = {analyze_image(after).sha256}
    result = assess(before, after, known_hashes=known)
    assert result.verdict is Verdict.NEEDS_REVIEW
    assert "exact_reuse" in result.codes()


def test_near_duplicate_of_stored_evidence_is_flagged() -> None:
    before = _textured(9)
    after = _textured(10)
    result = assess(before, after, known_phashes=[("ev-9", analyze_image(after).phash)])
    assert "near_duplicate" in result.codes()


def test_time_missing_is_insufficient_and_clean_checks_are_plausible() -> None:
    before = _textured(12)
    after = _textured(13)
    result = assess(before, after, known_phashes=[("ev-x", analyze_image(after).phash)])
    codes = result.codes()
    assert "near_duplicate" in codes or "time_missing" in codes
    assert verdict_for([Flag("time_missing", "insufficient", "")]) is (
        Verdict.INSUFFICIENT_EVIDENCE
    )
    assert verdict_for([]) is Verdict.PLAUSIBLE
    assert (
        verdict_for([Flag("x", "insufficient", ""), Flag("y", "review", "")])
        is Verdict.NEEDS_REVIEW
    )


def test_dated_pair_with_matching_scene_is_plausible() -> None:
    base = _textured(14, (320, 240))
    before = _jpeg_with_time(base, "2026:12:01 10:00:00")
    after = _jpeg_with_time(base, "2026:12:02 10:00:00")
    result = assess(before, after)
    assert result.verdict is Verdict.PLAUSIBLE
    assert result.codes() == []


def test_photo_older_than_complaint_needs_review() -> None:
    base = _textured(15, (320, 240))
    before = _jpeg_with_time(base, "2026:12:01 10:00:00")
    after = _jpeg_with_time(base, "2026:12:02 10:00:00")
    result = assess(before, after, complaint_at=datetime(2026, 12, 3, 9, 0, 0))
    assert result.verdict is Verdict.NEEDS_REVIEW
    assert "photo_predates_complaint" in result.codes()


# ---------------------------------------------------------------------------
# Plain-text summary for officers (no model)
# ---------------------------------------------------------------------------


def test_summary_for_each_verdict() -> None:
    assert "plausible" in summary_for(Verdict.PLAUSIBLE, []).lower()
    review = summary_for(Verdict.NEEDS_REVIEW, [Flag("cropped_reuse", "review", "crop reused")])
    assert "needs review" in review.lower()
    assert "crop reused" in review
    insufficient = summary_for(
        Verdict.INSUFFICIENT_EVIDENCE, [Flag("image_blurry", "insufficient", "photo is blurry")]
    )
    assert "insufficient evidence" in insufficient.lower()
    assert "photo is blurry" in insufficient

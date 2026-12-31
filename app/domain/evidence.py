"""Evidence forensics (Ext 4).

Deterministic checks that run before (and independently of) any vision model.
The model only describes what changed; this module decides whether the upload
looks clean, needs a human review, or cannot be judged.

Verdicts (three, and only three):

* ``NEEDS_REVIEW`` - a red flag fired (reuse, crop, location/time mismatch).
* ``INSUFFICIENT_EVIDENCE`` - the image cannot be judged (blur, no time, no
  comparable view).
* ``PLAUSIBLE`` - nothing to report; goes on to citizen confirmation.

Nothing here touches the database, the network or a model.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from io import BytesIO
from typing import Literal

import cv2
import numpy as np
from PIL import ExifTags, Image, ImageOps

from app.config import get_settings

Severity = Literal["review", "insufficient"]


class EvidenceError(ValueError):
    """Raised when bytes are not a usable image at all."""


class Verdict(StrEnum):
    PLAUSIBLE = "PLAUSIBLE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class ImageReport:
    sha256: str
    phash: int
    width: int
    height: int
    sharpness: float
    brightness: float
    contrast: float
    captured_at: datetime | None
    gps: tuple[float, float] | None
    camera: str | None


@dataclass(frozen=True)
class Flag:
    code: str
    severity: Severity
    detail: str


@dataclass(frozen=True)
class CropMatch:
    candidate_id: str
    inlier_ratio: float
    inliers: int
    pixel_diff: float | None
    is_reuse: bool


@dataclass(frozen=True)
class EvidenceAssessment:
    verdict: Verdict
    flags: tuple[Flag, ...] = field(default_factory=tuple)
    before: ImageReport | None = None
    after: ImageReport | None = None
    same_scene_ratio: float | None = None
    crop_match: CropMatch | None = None

    def codes(self) -> list[str]:
        return [f.code for f in self.flags]


# ---------------------------------------------------------------------------
# Imaging helpers
# ---------------------------------------------------------------------------


def _open(raw: bytes, max_bytes: int) -> Image.Image:
    if not raw:
        raise EvidenceError("empty image")
    if len(raw) > max_bytes:
        raise EvidenceError(f"image exceeds {max_bytes} bytes")
    try:
        with Image.open(BytesIO(raw)) as probe:
            probe.verify()
        img = Image.open(BytesIO(raw))
        img.load()
    except Exception as exc:
        raise EvidenceError(f"not a readable image: {type(exc).__name__}") from exc
    return ImageOps.exif_transpose(img).convert("RGB")


def _dhash(img: Image.Image, size: int = 8) -> int:
    gray = img.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.int16)
    left = pixels[:, :-1]
    right = pixels[:, 1:]
    bits = 0
    for bit in (left > right).flatten():
        bits = (bits << 1) | int(bit)
    return bits


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _rational(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _gps_coordinate(dms: object, ref: object, negative: str) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    degrees, minutes, seconds = (_rational(part) for part in dms)
    value = degrees + minutes / 60.0 + seconds / 3600.0
    if str(ref).upper().startswith(negative):
        value = -value
    return value if -180.0 <= value <= 180.0 else None


def _read_exif(img: Image.Image) -> tuple[datetime | None, tuple[float, float] | None, str | None]:
    try:
        exif = img.getexif()
    except Exception:
        return None, None, None

    captured: datetime | None = None
    for tag in (36867, 36868, 306):  # DateTimeOriginal, DateTimeDigitized, DateTime
        raw = exif.get(tag)
        if raw:
            try:
                captured = datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S")
                break
            except ValueError:
                continue

    gps: tuple[float, float] | None = None
    try:
        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
        if gps_ifd:
            lat = _gps_coordinate(gps_ifd.get(2), gps_ifd.get(1), "S")
            lon = _gps_coordinate(gps_ifd.get(4), gps_ifd.get(3), "W")
            if lat is not None and lon is not None:
                gps = (lat, lon)
    except Exception:
        gps = None

    camera: str | None = None
    try:
        make = str(exif.get(271) or "").strip()
        model = str(exif.get(272) or "").strip()
        camera = " ".join(part for part in (make, model) if part) or None
    except Exception:
        camera = None

    return captured, gps, camera


def analyze_image(raw: bytes) -> ImageReport:
    """Hash and measure one image.  Raises ``EvidenceError`` on unusable bytes."""
    settings = get_settings()
    img = _open(raw, settings.evidence_max_bytes)
    gray = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2GRAY)
    captured_at, gps, camera = _read_exif(Image.open(BytesIO(raw)))
    return ImageReport(
        sha256=hashlib.sha256(raw).hexdigest(),
        phash=_dhash(img),
        width=img.width,
        height=img.height,
        sharpness=float(cv2.Laplacian(gray, cv2.CV_64F).var()),
        brightness=float(gray.mean()) / 255.0,
        contrast=float(gray.std()) / 255.0,
        captured_at=captured_at,
        gps=gps,
        camera=camera,
    )


# ---------------------------------------------------------------------------
# Similarity: perceptual hash and ORB + RANSAC
# ---------------------------------------------------------------------------


def phash_similarity(a: int, b: int) -> float:
    """0.0-1.0 similarity between two 64-bit dHashes."""
    return 1.0 - _hamming(a, b) / 64.0


def _gray_working(img: Image.Image, max_side: int = 640) -> np.ndarray:
    scale = max_side / max(img.width, img.height)
    if scale < 1.0:
        img = img.resize((max(8, int(img.width * scale)), max(8, int(img.height * scale))))
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2GRAY)


def _matcher() -> cv2.BFMatcher:
    return cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)


def _describe(gray: np.ndarray) -> tuple[list[cv2.KeyPoint], np.ndarray | None]:
    orb = cv2.ORB_create(nfeatures=1000)  # type: ignore[attr-defined]
    keypoints, descriptors = orb.detectAndCompute(gray, None)
    return list(keypoints), descriptors


def orb_align(probe: Image.Image, candidate: Image.Image) -> tuple[float, int, float | None, bool]:
    """Match two images with ORB + RANSAC.

    Returns ``(inlier_ratio, inlier_count, aligned_pixel_diff, is_crop)``.
    ``is_crop`` is true when the probe's whole frame maps to a strictly smaller
    region inside the candidate, i.e. the probe is a cropped copy rather than a
    new photo of the same place.
    """
    probe_gray = _gray_working(probe)
    cand_gray = _gray_working(candidate)
    kp_a, des_a = _describe(probe_gray)
    kp_b, des_b = _describe(cand_gray)
    if des_a is None or des_b is None or len(kp_a) < 8 or len(kp_b) < 8:
        return 0.0, 0, None, False

    matches = sorted(_matcher().match(des_a, des_b), key=lambda m: m.distance)[:200]
    good = [m for m in matches if m.distance <= 64]
    if len(good) < 8:
        return 0.0, 0, None, False

    src = np.float32([kp_a[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kp_b[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    homography, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if homography is None or mask is None:
        return 0.0, 0, None, False

    inliers = int(mask.sum())
    # Share of tentative matches that survive RANSAC: high when the crop really
    # comes from the candidate, low when it is a coincidence.
    ratio = inliers / max(1, len(good))

    diff: float | None = None
    is_crop = False
    try:
        height, width = cand_gray.shape[:2]
        warped = cv2.warpPerspective(probe_gray, homography, (width, height))
        valid = cv2.warpPerspective(np.full_like(probe_gray, 255), homography, (width, height))
        region = valid > 127
        if int(region.sum()) >= 500:
            delta = np.abs(warped.astype(np.int16) - cand_gray.astype(np.int16))
            diff = float(delta[region].mean())

        ph, pw = probe_gray.shape[:2]
        corners = np.float32([[0, 0], [pw, 0], [pw, ph], [0, ph]]).reshape(-1, 1, 2)
        mapped = cv2.perspectiveTransform(corners, homography).reshape(-1, 2)
        inside = (
            (mapped[:, 0] >= -0.02 * width)
            & (mapped[:, 0] <= 1.02 * width)
            & (mapped[:, 1] >= -0.02 * height)
            & (mapped[:, 1] <= 1.02 * height)
        )
        box_w = float(mapped[:, 0].max() - mapped[:, 0].min())
        box_h = float(mapped[:, 1].max() - mapped[:, 1].min())
        is_crop = bool(inside.all()) and (box_w * box_h) < 0.95 * width * height
    except cv2.error:
        diff = None
    return round(ratio, 4), inliers, (round(diff, 2) if diff is not None else None), is_crop


def crop_match(probe: Image.Image, candidate: Image.Image, candidate_id: str) -> CropMatch:
    """Decide whether ``probe`` is a crop/rescale of ``candidate``."""
    settings = get_settings()
    ratio, inliers, diff, is_crop = orb_align(probe, candidate)
    confirmed = diff is None or diff <= settings.aligned_pixel_diff_max
    is_reuse = (
        inliers >= settings.crop_min_inliers
        and ratio >= settings.crop_similarity_threshold
        and confirmed
        and is_crop
    )
    return CropMatch(
        candidate_id=candidate_id,
        inlier_ratio=ratio,
        inliers=inliers,
        pixel_diff=diff,
        is_reuse=is_reuse,
    )


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6_371_000 * math.asin(min(1.0, math.sqrt(h)))


def _quality_flags(report: ImageReport, side: str) -> list[Flag]:
    settings = get_settings()
    flags: list[Flag] = []
    if report.sharpness < settings.blur_laplacian_variance_threshold:
        flags.append(Flag("image_blurry", "insufficient", f"{side} photo is blurry"))
    if report.brightness < settings.brightness_min or report.brightness > settings.brightness_max:
        flags.append(Flag("image_exposure", "insufficient", f"{side} photo is too dark or bright"))
    if report.contrast < settings.contrast_min:
        flags.append(Flag("image_low_contrast", "insufficient", f"{side} photo lacks detail"))
    if min(report.width, report.height) < 64:
        flags.append(Flag("image_too_small", "insufficient", f"{side} photo is too small"))
    return flags


def _time_flags(
    before: ImageReport, after: ImageReport, complaint_at: datetime | None
) -> list[Flag]:
    flags: list[Flag] = []
    if after.captured_at is None:
        flags.append(Flag("time_missing", "insufficient", "after photo has no capture time"))
        return flags
    after_at = after.captured_at
    if complaint_at is not None:
        if complaint_at.tzinfo is not None:
            complaint_at = complaint_at.replace(tzinfo=None)
        if after_at < complaint_at:
            flags.append(
                Flag("photo_predates_complaint", "review", "after photo predates the complaint")
            )
    if before.captured_at is not None and after_at <= before.captured_at:
        flags.append(Flag("time_order", "review", "after photo is not later than the before photo"))
    return flags


def _location_flags(
    before: ImageReport,
    after: ImageReport,
    complaint_gps: tuple[float, float] | None,
) -> list[Flag]:
    settings = get_settings()
    flags: list[Flag] = []
    if before.gps and after.gps and _haversine_m(before.gps, after.gps) > settings.gps_max_meters:
        flags.append(Flag("gps_mismatch", "review", "before and after GPS differ"))
    if (
        after.gps
        and complaint_gps
        and _haversine_m(after.gps, complaint_gps) > settings.gps_max_meters
    ):
        flags.append(Flag("gps_not_at_complaint", "review", "photo GPS differs from complaint"))
    return flags


def _reuse_flags(
    probe: ImageReport,
    known_hashes: frozenset[str] | set[str],
    known_phashes: list[tuple[str, int]],
) -> list[Flag]:
    settings = get_settings()
    flags: list[Flag] = []
    if probe.sha256 in known_hashes:
        flags.append(Flag("exact_reuse", "review", "identical file already submitted"))
        return flags  # exact match is enough; near-duplicate detail is noise
    if known_phashes:
        best_id, best_sim = max(
            ((rid, phash_similarity(probe.phash, ph)) for rid, ph in known_phashes),
            key=lambda item: item[1],
        )
        if best_sim * 100.0 >= settings.reuse_hamming_threshold:
            flags.append(
                Flag(
                    "near_duplicate",
                    "review",
                    f"image is {best_sim:.0%} similar to stored evidence {best_id}",
                )
            )
    return flags


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def assess(
    before_raw: bytes,
    after_raw: bytes,
    *,
    complaint_at: datetime | None = None,
    complaint_gps: tuple[float, float] | None = None,
    known_hashes: set[str] | frozenset[str] = frozenset(),
    known_phashes: list[tuple[str, int]] | None = None,
    candidates: list[tuple[str, bytes]] | None = None,
) -> EvidenceAssessment:
    """Run every deterministic check on a before/after pair.

    ``candidates`` are other stored evidence photos; they are only compared
    with ORB after their perceptual hash is already close (``known_phashes``),
    so the expensive matching is bounded.
    """
    settings = get_settings()
    before = analyze_image(before_raw)
    after = analyze_image(after_raw)

    flags: list[Flag] = []
    flags.extend(_quality_flags(before, "before"))
    flags.extend(_quality_flags(after, "after"))
    flags.extend(_time_flags(before, after, complaint_at))
    flags.extend(_location_flags(before, after, complaint_gps))
    flags.extend(_reuse_flags(after, known_hashes, known_phashes or []))

    same_scene: float | None = None
    before_img = _open(before_raw, settings.evidence_max_bytes)
    after_img = _open(after_raw, settings.evidence_max_bytes)
    scene_ratio, scene_inliers, _, _ = orb_align(before_img, after_img)
    if scene_inliers or scene_ratio:
        same_scene = scene_ratio
        if scene_inliers < settings.scene_min_inliers:
            flags.append(
                Flag(
                    "location_mismatch",
                    "review",
                    "before and after photos share no fixed features (walls, poles)",
                )
            )

    best_crop: CropMatch | None = None
    # The before photo is itself stored evidence: an after photo that is just a
    # crop/rescale of it is a reuse, not a repair.
    pool = [("before", before_raw), *(candidates or [])][:20]
    for candidate_id, candidate_raw in pool:
        try:
            candidate_img = _open(candidate_raw, settings.evidence_max_bytes)
        except EvidenceError:
            continue
        match = crop_match(after_img, candidate_img, candidate_id)
        if best_crop is None or match.inliers > best_crop.inliers:
            best_crop = match
        if match.is_reuse:
            break
    if best_crop is not None and best_crop.is_reuse:
        flags.append(
            Flag(
                "cropped_reuse",
                "review",
                f"after photo overlaps stored evidence {best_crop.candidate_id}",
            )
        )

    return EvidenceAssessment(
        verdict=verdict_for(flags),
        flags=tuple(flags),
        before=before,
        after=after,
        same_scene_ratio=same_scene,
        crop_match=best_crop,
    )


def assess_single(raw: bytes) -> tuple[Verdict, tuple[Flag, ...], ImageReport]:
    """Quality-check one uploaded photo (no model involved)."""
    report = analyze_image(raw)
    flags = tuple(_quality_flags(report, "upload"))
    return verdict_for(flags), flags, report


def verdict_for(flags: list[Flag] | tuple[Flag, ...]) -> Verdict:
    """Highest severity wins: review > insufficient > plausible."""
    if any(f.severity == "review" for f in flags):
        return Verdict.NEEDS_REVIEW
    if any(f.severity == "insufficient" for f in flags):
        return Verdict.INSUFFICIENT_EVIDENCE
    return Verdict.PLAUSIBLE


def summary_for(verdict: Verdict, flags: list[Flag] | tuple[Flag, ...]) -> str:
    """One plain sentence an officer (or a prompt) can read directly."""
    if verdict is Verdict.PLAUSIBLE:
        return "No red flags found: the evidence looks plausible."
    label = "needs review" if verdict is Verdict.NEEDS_REVIEW else "has insufficient evidence"
    reasons = "; ".join(dict.fromkeys(f.detail for f in flags)) or "no detail"
    return f"This photo {label}: {reasons}."

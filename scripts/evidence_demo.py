"""Ext 4 evidence demo: generate sample photos and run the deterministic checks.

Usage:
    .venv\\Scripts\\python.exe scripts\\evidence_demo.py

No database, network or model needed.
"""

from __future__ import annotations

import sys
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain.evidence import assess, summary_for
from app.domain.evidence_service import bucket_for


def _scene(hole: bool) -> bytes:
    """A synthetic street: grey road, white lane line, darker pothole."""
    rng = np.random.default_rng(0 if hole else 1)
    road = np.clip(rng.normal(128, 90, (360, 480, 3)), 0, 255).astype(np.uint8)
    img = Image.fromarray(road)
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 40, 480, 90), fill=(200, 200, 205))  # wall
    draw.rectangle((60, 200, 420, 220), fill=(240, 240, 240))  # lane line
    if hole:
        draw.ellipse((200, 240, 300, 290), fill=(40, 40, 40))  # pothole
    else:
        draw.rectangle((200, 240, 300, 290), fill=(140, 140, 140))  # patched
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def main() -> int:
    before = _scene(hole=True)
    after = _scene(hole=False)
    crop_buf = BytesIO()
    Image.open(BytesIO(before)).crop((40, 40, 400, 300)).save(crop_buf, format="JPEG", quality=92)
    cropped = crop_buf.getvalue()
    cases = [
        ("clean repair, no EXIF time (expected uncertain)", before, after),
        ("cropped reuse (expected NEEDS_REVIEW)", before, cropped),
    ]

    for label, before_raw, after_raw in cases:
        result = assess(before_raw, after_raw)
        print(f"\n{label}")
        print(f"  verdict  : {result.verdict.value}")
        print(f"  bucket   : {bucket_for(result.verdict.value)}")
        print(f"  summary  : {summary_for(result.verdict, result.flags)}")
        print(f"  flags    : {result.codes()}")
        print(f"  same scene ratio: {result.same_scene_ratio}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

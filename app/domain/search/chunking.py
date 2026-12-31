"""Deterministic structure-aware chunking (spec 11.2 step 3). Pure code."""

from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256

TARGET_TOKENS = 600
MAX_TOKENS = 800
OVERLAP_TOKENS = 80
CHUNKER_VERSION = "1"


@dataclass(frozen=True)
class Section:
    heading_path: tuple[str, ...]
    text: str
    language: str


@dataclass(frozen=True)
class Chunk:
    position: int
    heading_path: str
    text: str
    token_count: int
    language: str
    content_hash: str


def content_hash(heading_path: str, text: str) -> str:
    return sha256(f"{heading_path}\n{text}".encode()).hexdigest()


def _split_window(words: list[str]) -> list[str]:
    """Sliding token window: target 600, never over 800, overlap 80."""
    if len(words) <= MAX_TOKENS:
        return [" ".join(words)] if words else []
    pieces: list[str] = []
    start = 0
    while start < len(words):
        end = min(start + TARGET_TOKENS, len(words))
        # If a section ends just past the target, include the short remainder.
        if len(words) - end <= OVERLAP_TOKENS:
            end = len(words)
        pieces.append(" ".join(words[start:end]))
        if end >= len(words):
            break
        next_start = end - OVERLAP_TOKENS
        if next_start <= start:
            next_start = start + TARGET_TOKENS
        start = next_start
    return pieces


def chunk_sections(
    sections: Sequence[Section],
    *,
    target_tokens: int = TARGET_TOKENS,
    max_tokens: int = MAX_TOKENS,
    overlap: int = OVERLAP_TOKENS,
) -> list[Chunk]:
    """Split sections into 400-800 token chunks, respecting heading paths."""
    del target_tokens, max_tokens, overlap  # fixed by CHUNKER_VERSION for determinism
    chunks: list[Chunk] = []
    for section in sections:
        text = " ".join(section.text.split())
        if not text:
            continue
        heading = " > ".join(section.heading_path) if section.heading_path else ""
        for piece in _split_window(text.split()):
            token_count = len(piece.split())
            chunks.append(
                Chunk(
                    position=len(chunks),
                    heading_path=heading,
                    text=piece,
                    token_count=token_count,
                    language=section.language,
                    content_hash=content_hash(heading, piece),
                )
            )
    return chunks


@dataclass(frozen=True)
class DiffPlan:
    reused_hashes: frozenset[str]
    to_embed_hashes: tuple[str, ...]
    removed_hashes: tuple[str, ...]


def diff_plan(previous_hashes: Sequence[str], chunks: Sequence[Chunk]) -> DiffPlan:
    """Compare a new chunk set with the previous active version's content hashes."""
    previous = set(previous_hashes)
    current = {chunk.content_hash for chunk in chunks}
    reused = frozenset(previous & current)
    removed = tuple(sorted(previous - current))
    to_embed = tuple(chunk.content_hash for chunk in chunks if chunk.content_hash not in previous)
    # Keep first-seen order while de-duplicating repeated chunks in the same document.
    deduped = tuple(dict.fromkeys(to_embed))
    return DiffPlan(reused_hashes=reused, to_embed_hashes=deduped, removed_hashes=removed)

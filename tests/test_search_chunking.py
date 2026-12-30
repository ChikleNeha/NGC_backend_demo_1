"""Pure search tests: deterministic chunking, version diff and RRF."""

from app.domain.search.chunking import Chunk, Section, chunk_sections, diff_plan
from app.domain.search.parsing import detect_language, parse_markdown
from app.domain.search.retrieval import rrf_merge


def test_chunking_is_deterministic_and_keeps_heading_path() -> None:
    sections = [
        Section(("Water", "Leaks"), "Report a leaking pipeline. " * 80, "en"),
        Section(("Water", "Tanker"), "Request an emergency water tanker.", "en"),
    ]
    first = chunk_sections(sections)
    second = chunk_sections(sections)
    assert first == second
    assert first
    assert first[0].heading_path == "Water > Leaks"
    assert any(chunk.heading_path == "Water > Tanker" for chunk in first)
    positions = [chunk.position for chunk in first]
    assert positions == list(range(len(first)))
    assert all(chunk.token_count <= 800 for chunk in first)


def test_large_section_has_overlap_and_stays_within_budget() -> None:
    words = " ".join(f"word{i}" for i in range(900))
    chunks = chunk_sections([Section(("Policy",), words, "en")])
    assert len(chunks) >= 2
    assert all(chunk.token_count <= 800 for chunk in chunks)
    # Overlap means the tail of the first chunk is the head of the second.
    first_words = chunks[0].text.split()
    second_words = chunks[1].text.split()
    assert first_words[-80:] == second_words[:80]


def test_version_diff_keeps_unchanged_hashes_and_marks_removals() -> None:
    old = chunk_sections(
        [
            Section(("A",), "unchanged paragraph about water supply", "en"),
            Section(("B",), "old paragraph about drainage", "en"),
        ]
    )
    new = chunk_sections(
        [
            Section(("A",), "unchanged paragraph about water supply", "en"),
            Section(("B",), "new paragraph about street lights", "en"),
        ]
    )
    plan = diff_plan([chunk.content_hash for chunk in old], new)
    unchanged = old[0].content_hash
    assert unchanged in plan.reused_hashes
    assert unchanged not in plan.to_embed_hashes
    assert old[1].content_hash in plan.removed_hashes
    assert new[1].content_hash in plan.to_embed_hashes


def test_rrf_merge_orders_documents_present_in_both_lists_first() -> None:
    fused = rrf_merge([["a", "b", "c"], ["c", "d"]], k=60)
    ids = [item for item, _ in fused]
    assert ids[0] == "c"
    assert set(ids) == {"a", "b", "c", "d"}


def test_language_detection_and_markdown_parsing() -> None:
    assert detect_language("Water supply complaint in English") == "en"
    assert detect_language("पाणी पुरवठा आहे आणि नळ बंद आहे") == "mr"
    assert detect_language("पानी की शिकायत है और पाइप टूटा है") == "hi"
    sections = parse_markdown("# Water\n\nLeak details.\n\n## Tanker\n\nRequest a tanker.")
    assert [section.heading_path for section in sections] == [("Water",), ("Water", "Tanker")]
    assert isinstance(sections[0], Section)
    assert isinstance(
        Chunk(
            position=0, heading_path="", text="x", token_count=1, language="en", content_hash="h"
        ),
        Chunk,
    )

"""The one place prompt text is concatenated (spec 8.2).

Fixed order, each with a token budget:
  1. system prompt (static, versioned)
  2. role and policy digest (static, with the reply language)
  3. tool specs, filtered by role
  4. conversation summary
  5. last 6 turns (masked)
  6. structured facts from tools and the database (compact JSON)
  7. retrieved evidence, top 5 chunks
  8. the current user message (masked), inside untrusted delimiters

Truncation order: drop oldest turns first, then lowest ranked chunks. Never drop the
system prompt, the tool specs or the current message. If it still does not fit the caller
must ask the user to shorten (ContextBudgetExceeded).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.domain.guard import wrap_untrusted
from app.domain.masking import mask_text
from app.llm.prompts import load_prompt
from app.llm.types import ChatMessage

SYSTEM_PROMPT_NAME = "assistant/system"
POLICY_DIGEST_NAME = "assistant/policy_digest"
SYSTEM_PROMPT_VERSION = "v2"
POLICY_DIGEST_VERSION = "v3"
PROMPT_VERSION = (
    f"{SYSTEM_PROMPT_NAME}/{SYSTEM_PROMPT_VERSION}+{POLICY_DIGEST_NAME}/{POLICY_DIGEST_VERSION}"
)

# Per-section token budgets (spec 8.2).
SYSTEM_BUDGET = 900
POLICY_DIGEST_BUDGET = 400
TOOL_SPECS_BUDGET = 1200
SUMMARY_BUDGET = 300
TURNS_BUDGET = 1200
FACTS_BUDGET = 800
EVIDENCE_BUDGET = 1500
TOTAL_BUDGET = 8000

MAX_TURNS = 6
MAX_EVIDENCE_CHUNKS = 5

SECTION_ORDER = (
    "system",
    "policy_digest",
    "tool_specs",
    "summary",
    "turns",
    "facts",
    "evidence",
    "current_message",
)

LANGUAGE_NAMES = {"en": "English", "mr": "Marathi", "hi": "Hindi"}


class ContextBudgetExceeded(Exception):
    """The mandatory parts do not fit; the user must shorten the message."""


@dataclass(frozen=True)
class TurnRecord:
    role: str  # user or assistant
    text_masked: str


@dataclass(frozen=True)
class EvidenceChunk:
    text: str
    source_id: str
    rank: int = 0  # lower is better


@dataclass(frozen=True)
class ContextSection:
    name: str
    text: str
    tokens: int


@dataclass(frozen=True)
class BuiltContext:
    sections: tuple[ContextSection, ...]
    prompt_version: str
    kept_turns: tuple[TurnRecord, ...]
    kept_chunks: tuple[EvidenceChunk, ...]
    dropped_turns: int
    dropped_chunks: int

    def section(self, name: str) -> ContextSection:
        for item in self.sections:
            if item.name == name:
                return item
        raise KeyError(name)

    @property
    def total_tokens(self) -> int:
        return sum(item.tokens for item in self.sections)

    @property
    def system(self) -> str:
        """Sections 1-4: the static instructions plus the summary."""
        return "\n\n".join(
            self.section(name).text
            for name in ("system", "policy_digest", "tool_specs", "summary")
            if self.section(name).text
        )

    def messages(self) -> tuple[ChatMessage, ...]:
        """Sections 5-8 as ordered messages, ending with the current user message."""
        messages: list[ChatMessage] = [
            ChatMessage(role=turn.role, content=turn.text_masked) for turn in self.kept_turns
        ]
        trailing = [
            self.section("facts").text,
            self.section("evidence").text,
        ]
        context_text = "\n\n".join(part for part in trailing if part)
        if context_text:
            messages.append(ChatMessage(role="user", content=context_text))
        messages.append(ChatMessage(role="user", content=self.section("current_message").text))
        return tuple(messages)


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _truncate_to_tokens(text: str, budget: int) -> str:
    if estimate_tokens(text) <= budget:
        return text
    if budget <= 0:
        return ""
    return text[: max(1, budget * 4)]


def _tool_specs_text(tools: Sequence[Any]) -> str:
    lines: list[str] = []
    for spec in tools:
        schema = spec.input_model.model_json_schema()
        lines.append(
            json.dumps(
                {
                    "name": spec.name,
                    "version": spec.version,
                    "description": spec.description,
                    "input_schema": schema,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        )
    return "\n".join(lines)


def _turns_text(turns: Sequence[TurnRecord]) -> str:
    return "\n".join(f"{turn.role}: {turn.text_masked}" for turn in turns)


def _chunks_text(chunks: Sequence[EvidenceChunk]) -> str:
    return "\n\n".join(f"[{chunk.source_id}] {chunk.text}" for chunk in chunks)


def _role_block(text: str, role: str) -> str:
    """Select the role-specific block from the policy digest (v3+)."""
    role_name = "staff" if role in ("officer", "admin") else "citizen"
    start = f"<!-- role:{role_name} -->"
    end = f"<!-- /role:{role_name} -->"
    if start not in text or end not in text:
        return text
    body = text.split(start, 1)[1].split(end, 1)[0]
    return body.strip()


def _language_line(language: str) -> str:
    name = LANGUAGE_NAMES.get(language, "English")
    resolved = language if language in LANGUAGE_NAMES else "en"
    return f"Reply language: {name} ({resolved}). Reply in this language."


def build_context(
    *,
    language: str,
    role: str,
    current_message: str,
    turns: Sequence[TurnRecord] = (),
    summary: str | None = None,
    tool_specs: Sequence[Any] = (),
    facts: Mapping[str, Any] | None = None,
    evidence: Sequence[EvidenceChunk] = (),
    total_budget: int = TOTAL_BUDGET,
) -> BuiltContext:
    """Assemble the prompt parts in the fixed §8.2 order with token budgets."""
    # 1. System prompt: never dropped.
    system_template = load_prompt(SYSTEM_PROMPT_NAME, SYSTEM_PROMPT_VERSION)
    system_text = _truncate_to_tokens(system_template.text.strip(), SYSTEM_BUDGET)

    # 2. Role and policy digest, with the reply language.
    digest_template = load_prompt(POLICY_DIGEST_NAME, POLICY_DIGEST_VERSION)
    digest_source = _role_block(digest_template.text.strip(), role)
    language_line = _language_line(language)
    digest_body = _truncate_to_tokens(
        digest_source,
        max(0, POLICY_DIGEST_BUDGET - estimate_tokens(language_line) - 1),
    )
    digest_text = f"{digest_body}\n{language_line}".strip()

    # 3. Tool specs: filtered by role, never dropped.
    allowed_tools = [spec for spec in tool_specs if role in spec.permissions]
    tools_text = _tool_specs_text(allowed_tools)
    if estimate_tokens(tools_text) > TOOL_SPECS_BUDGET:
        raise ContextBudgetExceeded("tool specs exceed their token budget")

    # 4. Conversation summary.
    summary_text = _truncate_to_tokens((summary or "").strip(), SUMMARY_BUDGET)

    # 5. Last 6 turns: drop oldest turns first until they fit.
    recent = list(turns[-MAX_TURNS:])
    dropped_turns = 0
    while recent and estimate_tokens(_turns_text(recent)) > TURNS_BUDGET:
        recent.pop(0)
        dropped_turns += 1

    # 6. Structured facts (compact JSON), inside untrusted delimiters.
    facts_text = ""
    if facts:
        raw_facts = json.dumps(facts, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        facts_text = wrap_untrusted(_truncate_to_tokens(raw_facts, FACTS_BUDGET - 6))

    # 7. Retrieved evidence, top 5 chunks, drop lowest ranked first until it fits.
    ranked = sorted(evidence, key=lambda chunk: chunk.rank)[:MAX_EVIDENCE_CHUNKS]
    dropped_chunks = 0
    while ranked and estimate_tokens(_chunks_text(ranked)) > EVIDENCE_BUDGET:
        ranked.pop()
        dropped_chunks += 1
    evidence_text = ""
    if ranked:
        evidence_text = wrap_untrusted(
            _truncate_to_tokens(_chunks_text(ranked), EVIDENCE_BUDGET - 6)
        )

    # 8. Current user message (masked) inside untrusted delimiters: never dropped.
    current_text = wrap_untrusted(mask_text(current_message))

    sections = (
        ContextSection("system", system_text, estimate_tokens(system_text)),
        ContextSection("policy_digest", digest_text, estimate_tokens(digest_text)),
        ContextSection("tool_specs", tools_text, estimate_tokens(tools_text)),
        ContextSection("summary", summary_text, estimate_tokens(summary_text)),
        ContextSection("turns", _turns_text(recent), estimate_tokens(_turns_text(recent))),
        ContextSection("facts", facts_text, estimate_tokens(facts_text)),
        ContextSection("evidence", evidence_text, estimate_tokens(evidence_text)),
        ContextSection("current_message", current_text, estimate_tokens(current_text)),
    )
    total = sum(section.tokens for section in sections)
    if total > total_budget:
        raise ContextBudgetExceeded("context does not fit the token budget")
    return BuiltContext(
        sections=sections,
        prompt_version=PROMPT_VERSION,
        kept_turns=tuple(recent),
        kept_chunks=tuple(ranked),
        dropped_turns=dropped_turns,
        dropped_chunks=dropped_chunks,
    )

"""Prompt files are versioned in the repository (spec 8.3): prompts/<name>/vN.md."""

import re
from dataclasses import dataclass
from pathlib import Path

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(?:/[a-z][a-z0-9_]*)*$")
VERSION_PATTERN = re.compile(r"^v[1-9][0-9]*$")
DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "prompts"


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    text: str


def load_prompt(name: str, version: str = "v1", *, root: Path | None = None) -> PromptTemplate:
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError("invalid prompt name")
    if not VERSION_PATTERN.fullmatch(version):
        raise ValueError("invalid prompt version")
    base = (root or DEFAULT_ROOT).resolve()
    path = (base / name / f"{version}.md").resolve()
    if base not in path.parents:
        raise ValueError("prompt path escapes the prompts directory")
    if not path.is_file():
        raise FileNotFoundError(f"prompt {name}/{version} not found")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"prompt {name}/{version} is empty")
    return PromptTemplate(name=name, version=version, text=text)

from pathlib import Path

import pytest

from app.llm.prompts import load_prompt


def test_prompt_loads_versioned_file(tmp_path: Path) -> None:
    prompt_dir = tmp_path / "understand"
    prompt_dir.mkdir()
    (prompt_dir / "v1.md").write_text("Classify the text.", encoding="utf-8")
    prompt = load_prompt("understand", "v1", root=tmp_path)
    assert prompt.name == "understand"
    assert prompt.version == "v1"
    assert prompt.text == "Classify the text."


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("../secret", "v1"),
        ("Understand", "v1"),
        ("understand", "1"),
        ("understand", "v0"),
        ("understand", "../v1"),
    ],
)
def test_prompt_rejects_invalid_name_or_version(tmp_path: Path, name: str, version: str) -> None:
    with pytest.raises(ValueError):
        load_prompt(name, version, root=tmp_path)


def test_prompt_missing_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_prompt("understand", "v1", root=tmp_path)


def test_prompt_empty_file_is_an_error(tmp_path: Path) -> None:
    prompt_dir = tmp_path / "understand"
    prompt_dir.mkdir()
    (prompt_dir / "v1.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_prompt("understand", "v1", root=tmp_path)

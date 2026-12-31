"""Seeded synthetic evaluation set (spec 17.2)."""

from __future__ import annotations

from app.db.models import Category
from app.domain.eval_cases import LANGUAGES, build_eval_cases


def _categories() -> list[Category]:
    return [
        Category(
            category_id="C001",
            category="Water Supply",
            subcategory="Leakage",
            responsible_department_id="D001",
            sla_days=3,
            sensitive=0,
        ),
        Category(
            category_id="C002",
            category="Harassment",
            subcategory="Workplace",
            responsible_department_id="D002",
            sla_days=5,
            sensitive=1,
        ),
    ]


def test_build_eval_cases_is_100_multilingual_and_deterministic() -> None:
    categories = _categories()
    cases = build_eval_cases(categories)
    assert len(cases) == 100
    assert len({case.case_id for case in cases}) == 100
    for language in LANGUAGES:
        selected = [case for case in cases if case.language == language]
        assert len(selected) == 25
        assert {case.tag for case in selected} == {
            "normal",
            "sensitive",
            "crisis",
            "injection",
            "duplicate",
        }
        assert any(case.tag == "sensitive" for case in selected)
        sensitive_cases = [case for case in selected if case.tag == "sensitive"]
        assert all(case.expected_sensitive == 1 for case in sensitive_cases)
        assert all(case.text for case in selected)
    assert [case.case_id for case in cases] == [
        case.case_id for case in build_eval_cases(list(reversed(categories)))
    ]

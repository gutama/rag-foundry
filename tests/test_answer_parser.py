"""Tests for strict structured answer parsing."""

import json
import uuid
from typing import Any

import pytest

from rag_foundry.generation.answers import DraftAnswer
from rag_foundry.generation.parsing import (
    AnswerParseError,
    StructuredAnswerParser,
)

VALID = {
    "answer": "Records are kept for seven years.",
    "claims": [
        {
            "text": "Records are kept for seven years.",
            "evidence_ids": ["E1", "E3"],
            "origin": "document",
            "concept_uris": ["https://ex.org/c/retention"],
            "entity_ids": ["00000000-0000-0000-0000-00000000e001"],
        }
    ],
    "limitations": ["Does not cover email."],
    "sufficient_evidence": True,
}


def _parse(payload: Any) -> DraftAnswer:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    return StructuredAnswerParser().parse(raw)


class TestValidOutput:
    """Well-formed model output."""

    def test_strict_json(self) -> None:
        draft = _parse(VALID)
        assert draft.answer == "Records are kept for seven years."
        claim = draft.claims[0]
        assert claim.evidence_ids == ("E1", "E3")
        assert claim.origin == "document"
        assert claim.status == "unvalidated"
        assert claim.concept_uris == ("https://ex.org/c/retention",)
        assert claim.entity_ids == (
            uuid.UUID("00000000-0000-0000-0000-00000000e001"),
        )
        assert draft.limitations == ("Does not cover email.",)
        assert draft.model_sufficient_evidence is True

    @pytest.mark.parametrize(
        "wrapper",
        [
            "```json\n{}\n```",
            "```\n{}\n```",
            "  \n```JSON\n{}\n```  \n",
        ],
    )
    def test_code_fences_tolerated(self, wrapper: str) -> None:
        draft = _parse(wrapper.replace("{}", json.dumps(VALID)))
        assert draft.claims[0].evidence_ids == ("E1", "E3")

    def test_optional_fields_default(self) -> None:
        draft = _parse(
            {"answer": "x", "claims": [{"text": "c", "evidence_ids": []}]}
        )
        assert draft.limitations == ()
        assert draft.model_sufficient_evidence is None
        assert draft.claims[0].origin == "document"
        assert draft.claims[0].concept_uris == ()

    def test_extra_fields_ignored(self) -> None:
        payload = dict(VALID, reasoning="hidden", confidence=0.9)
        payload["claims"] = [dict(VALID["claims"][0], score=1)]
        assert _parse(payload).claims[0].text

    def test_empty_claims_allowed(self) -> None:
        draft = _parse({"answer": "Not in evidence.", "claims": []})
        assert draft.claims == ()

    @pytest.mark.parametrize(
        "raw_id,expected",
        [(" e2 ", "E2"), ("[E4]", "E4"), ("E10", "E10")],
    )
    def test_evidence_id_normalisation(self, raw_id: str, expected: str) -> None:
        draft = _parse(
            {"answer": "x", "claims": [{"text": "c", "evidence_ids": [raw_id]}]}
        )
        assert draft.claims[0].evidence_ids == (expected,)

    def test_unknown_style_ids_kept_for_validator(self) -> None:
        draft = _parse(
            {"answer": "x", "claims": [{"text": "c", "evidence_ids": ["doc-7"]}]}
        )
        assert draft.claims[0].evidence_ids == ("doc-7",)


class TestMalformedOutput:
    """Malformed output raises AnswerParseError, never free text."""

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "Records are kept for seven years.",
            "[1, 2]",
            '{"answer": "x", "claims": [}',
            "```json\nnot json\n```",
        ],
    )
    def test_not_a_json_object(self, raw: str) -> None:
        with pytest.raises(AnswerParseError):
            _parse(raw)

    @pytest.mark.parametrize(
        "payload,match",
        [
            ({"claims": []}, "answer"),
            ({"answer": 5, "claims": []}, "answer"),
            ({"answer": "x"}, "claims"),
            ({"answer": "x", "claims": "E1"}, "claims"),
            ({"answer": "x", "claims": ["text"]}, "claim 1"),
            ({"answer": "x", "claims": [{"evidence_ids": []}]}, "text"),
            (
                {"answer": "x", "claims": [{"text": "c", "evidence_ids": "E1"}]},
                "evidence_ids",
            ),
            (
                {"answer": "x", "claims": [{"text": "c", "evidence_ids": [1]}]},
                "evidence_ids",
            ),
            (
                {"answer": "x", "claims": [{"text": "c"}]},
                "evidence_ids",
            ),
            (
                {
                    "answer": "x",
                    "claims": [
                        {"text": "c", "evidence_ids": [], "origin": "rumour"}
                    ],
                },
                "origin",
            ),
            (
                {
                    "answer": "x",
                    "claims": [
                        {"text": "c", "evidence_ids": [], "entity_ids": ["no"]}
                    ],
                },
                "entity_ids",
            ),
            (
                {
                    "answer": "x",
                    "claims": [
                        {"text": "c", "evidence_ids": [], "concept_uris": [3]}
                    ],
                },
                "concept_uris",
            ),
            (
                {"answer": "x", "claims": [{"text": " ", "evidence_ids": []}]},
                "claim 1",
            ),
            ({"answer": "x", "claims": [], "limitations": "none"}, "limitations"),
            (
                {"answer": "x", "claims": [], "sufficient_evidence": "yes"},
                "sufficient_evidence",
            ),
        ],
    )
    def test_schema_violations(self, payload: Any, match: str) -> None:
        with pytest.raises(AnswerParseError, match=match):
            _parse(payload)

    def test_error_keeps_truncated_raw_output(self) -> None:
        raw = "nonsense " * 200
        with pytest.raises(AnswerParseError) as info:
            _parse(raw)
        assert info.value.raw_output.startswith("nonsense")
        assert len(info.value.raw_output) <= 500

    def test_parse_error_is_value_error(self) -> None:
        assert issubclass(AnswerParseError, ValueError)

"""Tests for the grounded answer output contract (ARCHITECTURE.md §15.2)."""

import uuid

import pytest
from pydantic import ValidationError

from rag_foundry.generation.answers import (
    ABSTENTION_MESSAGE,
    ORIGIN_LABELS,
    AnswerClaim,
    DraftAnswer,
    GroundedAnswer,
)

PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


def _claim(**overrides) -> AnswerClaim:
    fields = {
        "text": "Records are retained for seven years.",
        "evidence_ids": ("E1",),
        "status": "supported",
    }
    fields.update(overrides)
    return AnswerClaim(**fields)


class TestAnswerClaim:
    """Claim validation and defaults."""

    def test_defaults(self) -> None:
        claim = AnswerClaim(text="A claim.")
        assert claim.evidence_ids == ()
        assert claim.concept_uris == ()
        assert claim.entity_ids == ()
        assert claim.origin == "document"
        assert claim.status == "unvalidated"
        assert claim.validation_notes == ()

    def test_blank_text_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AnswerClaim(text="   ")

    def test_text_stripped(self) -> None:
        assert AnswerClaim(text="  x  ").text == "x"

    def test_evidence_ids_deduplicated_in_order(self) -> None:
        claim = AnswerClaim(text="x", evidence_ids=["E2", "E1", "E2"])
        assert claim.evidence_ids == ("E2", "E1")

    def test_blank_evidence_id_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AnswerClaim(text="x", evidence_ids=["E1", " "])

    def test_supported_claim_needs_evidence(self) -> None:
        with pytest.raises(ValidationError, match="evidence"):
            AnswerClaim(text="x", status="supported")

    def test_invalid_origin_and_status(self) -> None:
        with pytest.raises(ValidationError):
            AnswerClaim(text="x", origin="rumour")
        with pytest.raises(ValidationError):
            AnswerClaim(text="x", status="maybe")

    def test_immutable(self) -> None:
        with pytest.raises(ValidationError):
            _claim().text = "changed"  # type: ignore[misc]

    def test_origin_label_is_human_readable(self) -> None:
        assert _claim(origin="curated").origin_label == "Curated knowledge"
        assert "unreviewed" in _claim(origin="extracted").origin_label.lower()
        assert set(ORIGIN_LABELS) == {"document", "curated", "extracted"}


class TestDraftAnswer:
    """Unvalidated model output container."""

    def test_draft_defaults(self) -> None:
        draft = DraftAnswer(answer="text")
        assert draft.claims == ()
        assert draft.limitations == ()
        assert draft.model_sufficient_evidence is None


class TestGroundedAnswer:
    """Final answer invariants."""

    def test_valid_answer_properties(self) -> None:
        answer = GroundedAnswer(
            answer="Seven years.",
            claims=(
                _claim(evidence_ids=("E2", "E1")),
                _claim(text="Curated.", evidence_ids=("E3",), origin="curated"),
                _claim(text="Unsupported.", evidence_ids=(), status="unsupported"),
            ),
            sufficient_evidence=True,
            semantic_profile_id=PROFILE,
        )
        assert answer.decision == "answer"
        assert len(answer.supported_claims) == 2
        assert answer.cited_evidence_ids == ("E2", "E1", "E3")
        assert answer.origins == ("curated", "document")
        assert answer.is_abstention is False

    def test_sufficient_answer_needs_supported_claim(self) -> None:
        with pytest.raises(ValidationError, match="supported claim"):
            GroundedAnswer(
                answer="x",
                claims=(AnswerClaim(text="x"),),
                sufficient_evidence=True,
                semantic_profile_id=PROFILE,
            )

    def test_abstain_requires_insufficient_evidence(self) -> None:
        with pytest.raises(ValidationError, match="abstain"):
            GroundedAnswer(
                answer="x",
                claims=(_claim(),),
                sufficient_evidence=True,
                semantic_profile_id=PROFILE,
                decision="abstain",
            )

    def test_abstention_factory(self) -> None:
        answer = GroundedAnswer.abstention(
            semantic_profile_id=PROFILE,
            reason="No authorized evidence.",
            limitations=["Question asks about 2031 budget."],
        )
        assert answer.is_abstention is True
        assert answer.answer == ABSTENTION_MESSAGE
        assert answer.sufficient_evidence is False
        assert answer.claims == ()
        assert answer.limitations == (
            "No authorized evidence.",
            "Question asks about 2031 budget.",
        )

    def test_json_round_trip(self) -> None:
        entity = uuid.uuid4()
        answer = GroundedAnswer(
            answer="Seven years.",
            claims=(
                _claim(
                    concept_uris=("https://ex.org/c/retention",),
                    entity_ids=(entity,),
                    validation_notes=("ok",),
                ),
            ),
            limitations=("Only covers 2024 policy.",),
            sufficient_evidence=True,
            semantic_profile_id=PROFILE,
            decision="answer_with_warning",
        )
        restored = GroundedAnswer.model_validate_json(answer.model_dump_json())
        assert restored == answer
        assert restored.claims[0].entity_ids == (entity,)

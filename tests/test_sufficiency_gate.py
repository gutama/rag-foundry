"""Tests for the sufficiency gate and abstention rules (ADR-0020)."""

import uuid
from typing import Any, Dict, Sequence

import pytest
from pydantic import ValidationError

from rag_foundry.generation.answers import ABSTENTION_MESSAGE, AnswerClaim
from rag_foundry.generation.sufficiency import (
    SufficiencyGate,
    SufficiencyPolicy,
)
from rag_foundry.retrieval.models import AbstentionResult

PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


def _claim(text: str, status: str = "supported", **kw: Any) -> AnswerClaim:
    fields: Dict[str, Any] = {
        "text": text,
        "evidence_ids": ("E1",) if status != "unsupported" else (),
        "status": status,
    }
    fields.update(kw)
    return AnswerClaim(**fields)


SUPPORTED = _claim("Records are kept seven years.")
SUPPORTED_2 = _claim("Retention starts at fiscal year end.")
UNSUPPORTED = _claim("Email is kept forever.", "unsupported")
REJECTED = _claim("The board approved it in 2019.", "rejected")


def _evaluate(claims: Sequence[AnswerClaim], **kw: Any):
    fields: Dict[str, Any] = {"evidence_count": 3}
    fields.update(kw)
    return SufficiencyGate().evaluate(claims, **fields)


class TestDecisions:
    """Decision rules."""

    def test_all_supported_answers(self) -> None:
        result = _evaluate([SUPPORTED, SUPPORTED_2])
        assert result.decision == "answer"
        assert result.supported_count == 2
        assert result.supported_ratio == 1.0
        assert result.reasons == ()

    def test_retrieval_abstention_passes_through(self) -> None:
        result = _evaluate(
            [SUPPORTED],
            retrieval_abstention=AbstentionResult(
                abstained=True, reason="No matching evidence."
            ),
        )
        assert result.decision == "abstain"
        assert result.reasons[0] == "No matching evidence."

    def test_retrieval_abstention_without_reason(self) -> None:
        result = _evaluate(
            [SUPPORTED], retrieval_abstention=AbstentionResult(abstained=True)
        )
        assert result.decision == "abstain"
        assert "Retrieval" in result.reasons[0]

    def test_non_abstaining_retrieval_ignored(self) -> None:
        result = _evaluate(
            [SUPPORTED], retrieval_abstention=AbstentionResult(abstained=False)
        )
        assert result.decision == "answer"

    def test_too_little_evidence_abstains(self) -> None:
        result = _evaluate([SUPPORTED], evidence_count=0)
        assert result.decision == "abstain"
        assert "evidence" in result.reasons[0]

    def test_no_claims_abstains(self) -> None:
        result = _evaluate([])
        assert result.decision == "abstain"
        assert "claims" in result.reasons[0]

    def test_no_supported_claims_abstains(self) -> None:
        result = _evaluate([UNSUPPORTED, REJECTED])
        assert result.decision == "abstain"
        assert result.supported_ratio == 0.0

    def test_low_ratio_abstains(self) -> None:
        result = _evaluate([SUPPORTED, UNSUPPORTED, REJECTED])
        assert result.decision == "abstain"
        assert "1 of 3" in result.reasons[0]

    def test_partial_support_warns(self) -> None:
        result = _evaluate([SUPPORTED, SUPPORTED_2, UNSUPPORTED])
        assert result.decision == "answer_with_warning"
        assert result.supported_ratio == pytest.approx(2 / 3)

    def test_model_insufficiency_warns(self) -> None:
        result = _evaluate([SUPPORTED], model_sufficient=False)
        assert result.decision == "answer_with_warning"
        assert any("model" in r.lower() for r in result.reasons)

    def test_invalid_citations_warn_by_default(self) -> None:
        result = _evaluate(
            [SUPPORTED, SUPPORTED_2, REJECTED], invalid_citation_count=1
        )
        assert result.decision == "answer_with_warning"
        assert any("invalid citation" in r for r in result.reasons)

    def test_strict_invalid_citation_policy_abstains(self) -> None:
        result = SufficiencyGate(
            SufficiencyPolicy(abstain_on_invalid_citations=True)
        ).evaluate([SUPPORTED, REJECTED], evidence_count=2, invalid_citation_count=1)
        assert result.decision == "abstain"

    def test_min_supported_claims(self) -> None:
        result = SufficiencyGate(SufficiencyPolicy(min_supported_claims=2)).evaluate(
            [SUPPORTED], evidence_count=2
        )
        assert result.decision == "abstain"


class TestPolicy:
    """Policy validation."""

    def test_warn_ratio_not_below_abstain_ratio(self) -> None:
        with pytest.raises(ValidationError):
            SufficiencyPolicy(min_supported_ratio=0.8, warn_supported_ratio=0.5)

    def test_bounds(self) -> None:
        with pytest.raises(ValidationError):
            SufficiencyPolicy(min_supported_claims=0)
        with pytest.raises(ValidationError):
            SufficiencyPolicy(min_supported_ratio=1.2)


class TestFinalize:
    """Building the final GroundedAnswer."""

    def test_answer(self) -> None:
        gate = SufficiencyGate()
        claims = [SUPPORTED]
        answer = gate.finalize(
            "Records are kept seven years.",
            claims,
            gate.evaluate(claims, evidence_count=1),
            PROFILE,
            limitations=["Covers 2024 policy only."],
        )
        assert answer.decision == "answer"
        assert answer.sufficient_evidence is True
        assert answer.answer == "Records are kept seven years."
        assert answer.limitations == ("Covers 2024 policy only.",)
        assert answer.semantic_profile_id == PROFILE

    def test_warning_rewrites_answer_from_supported_claims(self) -> None:
        gate = SufficiencyGate()
        claims = [SUPPORTED, SUPPORTED_2, UNSUPPORTED]
        answer = gate.finalize(
            "Records are kept seven years from year end; email forever.",
            claims,
            gate.evaluate(claims, evidence_count=2),
            PROFILE,
        )
        assert answer.decision == "answer_with_warning"
        assert answer.answer == (
            "Records are kept seven years. Retention starts at fiscal year end."
        )
        assert "Not supported by authorized evidence: Email is kept forever." in (
            answer.limitations
        )
        assert answer.claims == tuple(claims)

    def test_model_text_kept_when_configured(self) -> None:
        gate = SufficiencyGate(SufficiencyPolicy(answer_text_mode="model"))
        claims = [SUPPORTED, SUPPORTED_2, UNSUPPORTED]
        answer = gate.finalize(
            "Model text.", claims, gate.evaluate(claims, evidence_count=2), PROFILE
        )
        assert answer.answer == "Model text."

    def test_warning_without_unsupported_claims_keeps_text(self) -> None:
        gate = SufficiencyGate()
        claims = [SUPPORTED]
        answer = gate.finalize(
            "Seven years.",
            claims,
            gate.evaluate(claims, evidence_count=1, model_sufficient=False),
            PROFILE,
        )
        assert answer.decision == "answer_with_warning"
        assert answer.answer == "Seven years."
        assert any("model" in item.lower() for item in answer.limitations)

    def test_abstention(self) -> None:
        gate = SufficiencyGate()
        claims = [UNSUPPORTED]
        answer = gate.finalize(
            "Email is kept forever.",
            claims,
            gate.evaluate(claims, evidence_count=2),
            PROFILE,
            limitations=["Model limitation."],
        )
        assert answer.is_abstention is True
        assert answer.answer == ABSTENTION_MESSAGE
        assert answer.sufficient_evidence is False
        assert "Model limitation." in answer.limitations
        assert (
            "Not supported by authorized evidence: Email is kept forever."
            in answer.limitations
        )
        assert answer.claims == (UNSUPPORTED,)

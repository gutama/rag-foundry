"""Sufficiency gate and abstention rules (ADR-0020, ARCHITECTURE.md §15).

After citation and terminology validation, the gate decides whether to
``answer``, ``answer_with_warning`` or ``abstain``. It abstains when
retrieval already abstained, too little evidence was supplied, or too few
claims are supported; it warns when some claims are unsupported, citations
were invalid, or the model itself reported insufficient evidence.

When an answer goes out with unsupported claims, the answer text is rebuilt
from the supported claims only (by default) and every unsupported portion
is stated in ``limitations`` rather than presented as fact.
"""

import uuid
from typing import List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_foundry.generation.answers import (
    AnswerClaim,
    AnswerDecision,
    GroundedAnswer,
)
from rag_foundry.retrieval.models import AbstentionResult

UNSUPPORTED_PREFIX = "Not supported by authorized evidence: "


class SufficiencyPolicy(BaseModel):
    """Thresholds deciding between answer, warning and abstention."""

    model_config = ConfigDict(frozen=True)

    min_evidence_count: int = Field(
        default=1, ge=1, description="Evidence records that must be supplied"
    )
    min_supported_claims: int = Field(
        default=1, ge=1, description="Supported claims needed to answer"
    )
    min_supported_ratio: float = Field(
        default=0.5, ge=0.0, le=1.0, description="Below this, abstain"
    )
    warn_supported_ratio: float = Field(
        default=1.0, ge=0.0, le=1.0, description="Below this, warn"
    )
    abstain_on_invalid_citations: bool = Field(
        default=False, description="Abstain if any citation id is invalid"
    )
    answer_text_mode: Literal["supported_claims", "model"] = Field(
        default="supported_claims",
        description="Answer text when some claims are not supported",
    )

    @model_validator(mode="after")
    def _check_ratios(self) -> "SufficiencyPolicy":
        """The warning ratio cannot be below the abstention ratio."""
        if self.warn_supported_ratio < self.min_supported_ratio:
            raise ValueError(
                "warn_supported_ratio must be >= min_supported_ratio"
            )
        return self


class SufficiencyResult(BaseModel):
    """Gate decision and its reasons."""

    model_config = ConfigDict(frozen=True)

    decision: AnswerDecision
    reasons: Tuple[str, ...] = Field(default=())
    supported_count: int = Field(ge=0)
    evaluated_count: int = Field(ge=0)
    supported_ratio: float = Field(ge=0.0, le=1.0)


class SufficiencyGate:
    """Decides whether and how an answer may be returned."""

    def __init__(self, policy: Optional[SufficiencyPolicy] = None) -> None:
        """Initialize the gate.

        Args:
            policy: Thresholds; defaults if omitted.
        """
        self.policy = policy or SufficiencyPolicy()

    def evaluate(
        self,
        claims: Sequence[AnswerClaim],
        evidence_count: int,
        retrieval_abstention: Optional[AbstentionResult] = None,
        model_sufficient: Optional[bool] = None,
        invalid_citation_count: int = 0,
    ) -> SufficiencyResult:
        """Evaluate validated claims.

        Args:
            claims: Claims after citation and terminology validation.
            evidence_count: Evidence records supplied to the model.
            retrieval_abstention: Retrieval-stage abstention, if any.
            model_sufficient: The model's own sufficiency judgement.
            invalid_citation_count: Invalid citation ids found.

        Returns:
            The decision with reasons and support statistics.
        """
        supported = sum(1 for c in claims if c.status == "supported")
        total = len(claims)
        ratio = supported / total if total else 0.0

        def result(decision: AnswerDecision, reasons: List[str]):
            return SufficiencyResult(
                decision=decision,
                reasons=tuple(reasons),
                supported_count=supported,
                evaluated_count=total,
                supported_ratio=ratio,
            )

        if retrieval_abstention is not None and retrieval_abstention.abstained:
            return result(
                "abstain",
                [
                    retrieval_abstention.reason
                    or "Retrieval found no sufficiently relevant evidence."
                ],
            )
        if evidence_count < self.policy.min_evidence_count:
            return result(
                "abstain", ["No authorized evidence was available to answer."]
            )
        if not total:
            return result(
                "abstain", ["The answer contained no verifiable claims."]
            )
        if supported < self.policy.min_supported_claims:
            return result(
                "abstain",
                [
                    f"Only {supported} claim(s) are supported by authorized "
                    f"evidence; {self.policy.min_supported_claims} required."
                ],
            )
        if ratio < self.policy.min_supported_ratio:
            return result(
                "abstain",
                [
                    f"Only {supported} of {total} claims are supported by "
                    "authorized evidence."
                ],
            )
        if invalid_citation_count and self.policy.abstain_on_invalid_citations:
            return result(
                "abstain",
                [
                    f"{invalid_citation_count} invalid citation(s) were "
                    "found and policy requires abstention."
                ],
            )

        reasons: List[str] = []
        if ratio < self.policy.warn_supported_ratio:
            reasons.append(
                f"{total - supported} of {total} claims are not supported "
                "by authorized evidence."
            )
        if invalid_citation_count:
            reasons.append(
                f"{invalid_citation_count} invalid citation(s) were rejected."
            )
        if model_sufficient is False:
            reasons.append(
                "The model reported that the evidence may be insufficient."
            )
        return result("answer_with_warning" if reasons else "answer", reasons)

    def finalize(
        self,
        answer_text: str,
        claims: Sequence[AnswerClaim],
        result: SufficiencyResult,
        semantic_profile_id: uuid.UUID,
        limitations: Sequence[str] = (),
    ) -> GroundedAnswer:
        """Build the final answer for a gate decision.

        Args:
            answer_text: Answer text after terminology checks.
            claims: Validated claims.
            result: Gate decision.
            semantic_profile_id: Active semantic profile.
            limitations: Limitations stated by the model.

        Returns:
            The grounded answer or explicit abstention.
        """
        not_supported = [c for c in claims if c.status != "supported"]
        unsupported_notes = [UNSUPPORTED_PREFIX + c.text for c in not_supported]

        if result.decision == "abstain":
            return GroundedAnswer.abstention(
                semantic_profile_id=semantic_profile_id,
                reason=result.reasons[0],
                limitations=[
                    *result.reasons[1:],
                    *limitations,
                    *unsupported_notes,
                ],
                claims=claims,
            )

        text = answer_text
        if not_supported and self.policy.answer_text_mode == "supported_claims":
            text = " ".join(c.text for c in claims if c.status == "supported")
        notes = list(
            dict.fromkeys([*limitations, *unsupported_notes, *result.reasons])
        )
        return GroundedAnswer(
            answer=text,
            claims=tuple(claims),
            limitations=tuple(notes),
            sufficient_evidence=True,
            semantic_profile_id=semantic_profile_id,
            decision=result.decision,
        )

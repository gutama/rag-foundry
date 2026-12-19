"""Grounded answer output contract (ARCHITECTURE.md §15.2, ADR-0013/0020).

A model's parsed output is a ``DraftAnswer``: its claims are unvalidated.
After citation validation, terminology checks and the sufficiency gate, the
service returns a ``GroundedAnswer`` whose claims carry a validation status
and a knowledge-origin label, so consumers can show which statements rest on
source documents, curated (approved) knowledge, or unreviewed extracted
knowledge.
"""

import uuid
from typing import Dict, Iterable, List, Literal, Optional, Tuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

KnowledgeOrigin = Literal["document", "curated", "extracted"]
ClaimStatus = Literal["unvalidated", "supported", "unsupported", "rejected"]
AnswerDecision = Literal["answer", "answer_with_warning", "abstain"]

ORIGIN_LABELS: Dict[str, str] = {
    "document": "Source document",
    "curated": "Curated knowledge",
    "extracted": "Extracted knowledge (unreviewed)",
}

ABSTENTION_MESSAGE = (
    "I cannot answer this question from the authorized evidence available."
)


def _unique(values: Iterable[str]) -> Tuple[str, ...]:
    """Return values with duplicates removed, keeping first occurrences."""
    seen: Dict[str, None] = {}
    for value in values:
        seen.setdefault(value, None)
    return tuple(seen)


class AnswerClaim(BaseModel):
    """One factual claim of an answer and the evidence it cites."""

    model_config = ConfigDict(frozen=True)

    text: str = Field(description="Claim text")
    evidence_ids: Tuple[str, ...] = Field(
        default=(), description="Cited evidence ids (E1, E2, ...)"
    )
    concept_uris: Tuple[str, ...] = Field(
        default=(), description="Taxonomy/ontology concepts the claim uses"
    )
    entity_ids: Tuple[uuid.UUID, ...] = Field(
        default=(), description="Entities the claim is about"
    )
    origin: KnowledgeOrigin = Field(
        default="document", description="Kind of knowledge supporting it"
    )
    status: ClaimStatus = Field(
        default="unvalidated", description="Validation outcome"
    )
    validation_notes: Tuple[str, ...] = Field(
        default=(), description="Why the claim got its status"
    )

    @field_validator("text")
    @classmethod
    def _check_text(cls, value: str) -> str:
        """Strip and reject blank claim text."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("Claim text cannot be blank")
        return stripped

    @field_validator("evidence_ids")
    @classmethod
    def _check_evidence_ids(cls, value: Tuple[str, ...]) -> Tuple[str, ...]:
        """Reject blank ids and drop duplicates."""
        if any(not item.strip() for item in value):
            raise ValueError("Evidence ids cannot be blank")
        return _unique(item.strip() for item in value)

    @model_validator(mode="after")
    def _check_supported(self) -> "AnswerClaim":
        """A supported claim must cite at least one evidence id."""
        if self.status == "supported" and not self.evidence_ids:
            raise ValueError("A supported claim must cite evidence")
        return self

    @property
    def origin_label(self) -> str:
        """Return the display label of the claim's knowledge origin."""
        return ORIGIN_LABELS[self.origin]


class DraftAnswer(BaseModel):
    """Parsed, not yet validated, model output."""

    model_config = ConfigDict(frozen=True)

    answer: str = Field(description="Answer text as generated")
    claims: Tuple[AnswerClaim, ...] = Field(default=(), description="Claims")
    limitations: Tuple[str, ...] = Field(
        default=(), description="Limitations stated by the model"
    )
    model_sufficient_evidence: Optional[bool] = Field(
        default=None, description="The model's own sufficiency judgement"
    )


class GroundedAnswer(BaseModel):
    """Validated answer returned to callers."""

    model_config = ConfigDict(frozen=True)

    answer: str = Field(description="Final answer text")
    claims: Tuple[AnswerClaim, ...] = Field(default=(), description="Claims")
    limitations: Tuple[str, ...] = Field(
        default=(), description="Unsupported portions and caveats"
    )
    sufficient_evidence: bool = Field(
        description="Whether evidence was sufficient to answer"
    )
    semantic_profile_id: uuid.UUID = Field(
        description="Semantic profile active for the answer"
    )
    decision: AnswerDecision = Field(
        default="answer", description="answer, answer_with_warning, abstain"
    )

    @model_validator(mode="after")
    def _check_consistency(self) -> "GroundedAnswer":
        """Keep the sufficiency flag, decision and claims consistent."""
        if self.decision == "abstain" and self.sufficient_evidence:
            raise ValueError(
                "An abstain decision cannot claim sufficient evidence"
            )
        if self.sufficient_evidence and not self.supported_claims:
            raise ValueError(
                "Sufficient evidence requires at least one supported claim"
            )
        return self

    @property
    def supported_claims(self) -> Tuple[AnswerClaim, ...]:
        """Return the claims validated as supported."""
        return tuple(c for c in self.claims if c.status == "supported")

    @property
    def cited_evidence_ids(self) -> Tuple[str, ...]:
        """Return evidence ids cited by supported claims, in order."""
        return _unique(
            eid for claim in self.supported_claims for eid in claim.evidence_ids
        )

    @property
    def origins(self) -> Tuple[str, ...]:
        """Return the sorted knowledge origins of supported claims."""
        return tuple(sorted({c.origin for c in self.supported_claims}))

    @property
    def is_abstention(self) -> bool:
        """Return True if the answer is an explicit abstention."""
        return self.decision == "abstain"

    @classmethod
    def abstention(
        cls,
        semantic_profile_id: uuid.UUID,
        reason: str,
        limitations: Iterable[str] = (),
        claims: Iterable[AnswerClaim] = (),
    ) -> "GroundedAnswer":
        """Build an explicit abstention answer.

        Args:
            semantic_profile_id: Active semantic profile.
            reason: Main reason for abstaining.
            limitations: Further unsupported portions.
            claims: Rejected or unsupported claims kept for audit.

        Returns:
            An abstaining ``GroundedAnswer``.
        """
        notes: List[str] = [reason, *limitations]
        return cls(
            answer=ABSTENTION_MESSAGE,
            claims=tuple(claims),
            limitations=_unique(n for n in notes if n.strip()),
            sufficient_evidence=False,
            semantic_profile_id=semantic_profile_id,
            decision="abstain",
        )

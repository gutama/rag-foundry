"""Tests for the grounded generation service (standard mode)."""

import uuid
from typing import Any

import pytest

from rag_foundry.generation.answers import ABSTENTION_MESSAGE
from rag_foundry.generation.gateway import ModelInvocationError
from rag_foundry.generation.profiles import UnapprovedModelProfileError
from rag_foundry.generation.service import GroundedGenerationService
from rag_foundry.generation.terminology import (
    TerminologyConsistencyChecker,
    TerminologyVocabulary,
)
from rag_foundry.retrieval.models import RetrievalFilter
from rag_foundry.retrieval.security import (
    SecurityAuthorizationError,
    SecurityContext,
)
from rag_foundry.taxonomy.models import SKOSConceptModel
from tests.generation_helpers import (
    CONTEXT,
    OTHER_WS,
    PROFILE,
    WS,
    StoredChunk,
    answer_json,
    build_stack,
    chat_profile,
)

POLICY = StoredChunk(
    "Financial records are retained for seven years after fiscal year end.",
    page=3,
)
SECRET = StoredChunk(
    "Financial records of the merger are sealed until 2030.", domain="legal"
)
FOREIGN = StoredChunk(
    "Financial records are destroyed after one year.", workspace_id=OTHER_WS
)
QUESTION = "How long are financial records retained?"
FILTER = RetrievalFilter(workspace_id=WS)


def _service(chunks, script, **kw: Any):
    retriever, provider, gateway, pipeline, validator = build_stack(
        chunks, script, kw.pop("profiles", None)
    )
    service = GroundedGenerationService(
        gateway=gateway,
        retrieval_pipeline=pipeline,
        citation_validator=validator,
        profile_id="balanced-local",
        **kw,
    )
    return service, provider, retriever


GOOD = answer_json(
    "Financial records are kept for seven years.",
    [
        {
            "text": "Financial records are retained for seven years.",
            "evidence_ids": ["E1"],
        }
    ],
)


class TestStandardMode:
    """End-to-end standard grounded generation."""

    @pytest.mark.asyncio
    async def test_supported_answer_with_trace(self) -> None:
        service, provider, _ = _service([POLICY, SECRET, FOREIGN], [GOOD])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)

        answer = result.answer
        assert answer.decision == "answer"
        assert answer.sufficient_evidence is True
        assert answer.cited_evidence_ids == ("E1",)
        assert answer.semantic_profile_id == PROFILE
        assert answer.claims[0].origin == "document"

        # Unauthorized chunks never reach the model.
        prompt = provider.calls[0]["messages"][1].content
        assert "seven years" in prompt
        assert "sealed" not in prompt
        assert "destroyed" not in prompt
        assert provider.calls[0]["response_format"] == "json"

        trace = result.trace
        assert trace.mode == "standard"
        assert trace.question == QUESTION
        assert trace.semantic_profile_id == PROFILE
        assert trace.user_id == "analyst"
        assert trace.supplied_evidence_ids == ("E1",)
        assert trace.supplied_chunk_ids == (POLICY.chunk_id,)
        assert trace.cited_evidence_ids == ("E1",)
        assert len(trace.model_invocations) == 1
        invocation = trace.model_invocations[0]
        assert invocation.profile_id == "balanced-local"
        assert invocation.data_classification == "internal"
        assert trace.sufficiency is not None
        assert trace.sufficiency.decision == "answer"
        assert trace.retrieval_metrics["sources_queried"] == ["lexical"]
        assert trace.duration_ms >= 0.0
        assert result.packet.ids == ("E1",)

    @pytest.mark.asyncio
    async def test_caller_filter_not_mutated(self) -> None:
        service, _, _ = _service([POLICY], [GOOD])
        flt = RetrievalFilter(workspace_id=WS)
        await service.answer(QUESTION, flt, CONTEXT, PROFILE)
        assert flt.security_domains == []

    @pytest.mark.asyncio
    async def test_unauthorized_workspace_raises_before_model(self) -> None:
        service, provider, retriever = _service([POLICY], [GOOD])
        with pytest.raises(SecurityAuthorizationError):
            await service.answer(
                QUESTION, RetrievalFilter(workspace_id=OTHER_WS), CONTEXT, PROFILE
            )
        assert provider.calls == []
        assert retriever.queries == []

    @pytest.mark.asyncio
    async def test_no_evidence_abstains_without_model_call(self) -> None:
        service, provider, _ = _service([POLICY], [GOOD])
        result = await service.answer(
            "Who painted the lobby mural?", FILTER, CONTEXT, PROFILE
        )
        assert result.answer.is_abstention is True
        assert result.answer.answer == ABSTENTION_MESSAGE
        assert provider.calls == []
        assert result.trace.model_invocations == ()

    @pytest.mark.asyncio
    async def test_parse_failure_abstains(self) -> None:
        service, _, _ = _service([POLICY], ["Seven years, trust me."])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert result.answer.is_abstention is True
        assert result.trace.parse_error is not None
        assert "could not be validated" in result.answer.limitations[0]
        assert len(result.trace.model_invocations) == 1

    @pytest.mark.asyncio
    async def test_fabricated_citation_rejected(self) -> None:
        output = answer_json(
            "Seven years, approved by the board.",
            [
                {
                    "text": "Financial records are retained for seven years.",
                    "evidence_ids": ["E1"],
                },
                {
                    "text": "Financial records rules were approved by the board.",
                    "evidence_ids": ["E7"],
                },
            ],
        )
        service, _, _ = _service([POLICY], [output])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert result.answer.decision == "answer_with_warning"
        assert result.answer.answer == (
            "Financial records are retained for seven years."
        )
        assert result.trace.invalid_evidence_ids == ("E7",)
        assert [i.code for i in result.trace.citation_issues] == ["unsupplied"]

    @pytest.mark.asyncio
    async def test_unsupported_answer_abstains(self) -> None:
        output = answer_json(
            "Ten years.",
            [
                {
                    "text": "Financial records are retained for ten years.",
                    "evidence_ids": ["E1"],
                }
            ],
        )
        service, _, _ = _service([POLICY], [output])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert result.answer.is_abstention is True

    @pytest.mark.asyncio
    async def test_terminology_applied_and_traced(self) -> None:
        vocab = TerminologyVocabulary.from_sources(
            concepts=[
                SKOSConceptModel(
                    scheme_uri="s",
                    uri="https://ex.org/c/retention",
                    pref_label="retention period",
                    alt_labels=["keep term"],
                )
            ]
        )
        output = answer_json(
            "The keep term is seven years.",
            [
                {
                    "text": "Financial records are retained for seven years.",
                    "evidence_ids": ["E1"],
                }
            ],
        )
        service, _, _ = _service(
            [POLICY],
            [output],
            terminology_checker=TerminologyConsistencyChecker(vocab),
        )
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert result.answer.answer == "The retention period is seven years."
        assert result.trace.terminology_findings[0].surface == "keep term"

    @pytest.mark.asyncio
    async def test_model_limitations_carried(self) -> None:
        output = answer_json(
            "Seven years.",
            [
                {
                    "text": "Financial records are retained for seven years.",
                    "evidence_ids": ["E1"],
                }
            ],
            limitations=["Email retention is not covered."],
        )
        service, _, _ = _service([POLICY], [output])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert "Email retention is not covered." in result.answer.limitations

    @pytest.mark.asyncio
    async def test_unapproved_profile_fails_closed(self) -> None:
        service, provider, _ = _service(
            [POLICY], [GOOD], profiles=[chat_profile(status="draft")]
        )
        with pytest.raises(UnapprovedModelProfileError):
            await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert provider.calls == []

    @pytest.mark.asyncio
    async def test_provider_failure_propagates(self) -> None:
        service, _, _ = _service([POLICY], [])
        with pytest.raises(ModelInvocationError):
            await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)

    @pytest.mark.asyncio
    async def test_data_classification_forwarded(self) -> None:
        service, _, _ = _service([POLICY], [GOOD])
        result = await service.answer(
            QUESTION, FILTER, CONTEXT, PROFILE, data_classification="confidential"
        )
        assert result.trace.model_invocations[0].data_classification == (
            "confidential"
        )

    @pytest.mark.asyncio
    async def test_blank_question_rejected(self) -> None:
        service, _, _ = _service([POLICY], [GOOD])
        with pytest.raises(ValueError, match="question"):
            await service.answer("  ", FILTER, CONTEXT, PROFILE)

    @pytest.mark.asyncio
    async def test_unknown_mode_rejected(self) -> None:
        service, _, _ = _service([POLICY], [GOOD])
        with pytest.raises(ValueError, match="mode"):
            await service.answer(QUESTION, FILTER, CONTEXT, PROFILE, mode="magic")

    @pytest.mark.asyncio
    async def test_revoked_access_after_retrieval_rejected(self) -> None:
        """Evidence re-authorization uses the caller's context at validation."""
        moved = StoredChunk(POLICY.text, page=3)
        service, _, _ = _service([moved], [GOOD])
        # Resolver says the chunk now lives in a domain the caller lacks.
        service.citation_validator.resolver = type(
            service.citation_validator.resolver
        )([moved.resolved().model_copy(update={"security_domain": "legal"})])
        result = await service.answer(QUESTION, FILTER, CONTEXT, PROFILE)
        assert result.answer.is_abstention is True
        assert result.trace.citation_issues[0].code == "unauthorized"

    @pytest.mark.asyncio
    async def test_assertions_outside_caller_workspace_dropped(self) -> None:
        from tests.test_citation_validator import _assertion

        service, provider, _ = _service([POLICY], [GOOD])
        foreign = _assertion(5, workspace_id=OTHER_WS, literal_value="1 year")
        await service.answer(
            QUESTION, FILTER, CONTEXT, PROFILE, assertions=[foreign]
        )
        assert "1 year" not in provider.calls[0]["messages"][1].content

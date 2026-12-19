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


EMAIL = StoredChunk("Email messages are retained for two years.", page=5)
COMBINED = "How long are financial records and email messages retained?"


def _curated(n: int, **overrides: Any):
    from tests.test_citation_validator import _assertion

    fields = {"source_chunk_ids": [POLICY.chunk_id]}
    fields.update(overrides)
    return _assertion(n, **fields)


LABELS = {
    "00000000-0000-0000-0000-00000000e001": "Financial records",
    "https://ex.org/onto#retentionPeriod": "retention period",
}


class TestCuratedKnowledgeMode:
    """Curated-only evidence selection (ADR-0013)."""

    @pytest.mark.asyncio
    async def test_curated_answer(self) -> None:
        extracted = _curated(
            2, origin="extracted", status="candidate", extraction_method="llm",
            confidence=0.5, literal_value="3 years",
        )
        output = answer_json(
            "The retention period for financial records is 7 years.",
            [
                {
                    "text": "The financial records retention period is 7 years.",
                    "evidence_ids": ["E2"],
                    "origin": "curated",
                }
            ],
        )
        service, provider, _ = _service([POLICY, EMAIL], [output])
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="curated_knowledge",
            assertions=[_curated(1), extracted], labels=LABELS,
        )
        assert result.answer.decision == "answer"
        assert result.answer.claims[0].origin == "curated"
        assert result.packet.curated_only is True
        assert [r.origin for r in result.packet.records] == ["document", "curated"]
        prompt = provider.calls[0]["messages"][1].content
        assert "3 years" not in prompt
        assert "Email messages" not in prompt
        assert result.trace.mode == "curated_knowledge"
        assert result.trace.supplied_assertion_ids == (_curated(1).id,)

    @pytest.mark.asyncio
    async def test_claim_without_curated_evidence_unsupported(self) -> None:
        output = answer_json(
            "Seven years.",
            [
                {
                    "text": "Financial records are retained for seven years.",
                    "evidence_ids": ["E1"],
                }
            ],
        )
        service, _, _ = _service([POLICY], [output])
        result = await service.answer(
            QUESTION, FILTER, CONTEXT, PROFILE, mode="curated_knowledge",
            assertions=[_curated(1)], labels=LABELS,
        )
        assert result.answer.is_abstention is True
        claim = result.answer.claims[0]
        assert claim.status == "unsupported"
        assert any("curated" in n for n in claim.validation_notes)

    @pytest.mark.asyncio
    async def test_no_curated_knowledge_abstains_without_model(self) -> None:
        service, provider, _ = _service([POLICY], [GOOD])
        result = await service.answer(
            QUESTION, FILTER, CONTEXT, PROFILE, mode="curated_knowledge"
        )
        assert result.answer.is_abstention is True
        assert provider.calls == []


def _decomposition(*questions: str) -> str:
    import json

    return json.dumps({"sub_questions": list(questions)})


SYNTHESIS = answer_json(
    "Financial records: seven years; email: two years.",
    [
        {
            "text": "Financial records are retained for seven years.",
            "evidence_ids": ["E1"],
        },
        {"text": "Email messages are retained for two years.", "evidence_ids": ["E2"]},
    ],
)


class TestDecomposedMode:
    """Sub-question decomposition with per-sub-question retrieval."""

    @pytest.mark.asyncio
    async def test_decomposed_answer(self) -> None:
        decomposition = _decomposition(
            "How long are financial records retained?",
            "How long are email messages kept?",
            "how long are financial records retained?",
        )
        service, provider, retriever = _service(
            [POLICY, EMAIL], [decomposition, SYNTHESIS]
        )
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="decomposed"
        )
        trace = result.trace
        assert trace.sub_questions == (
            "How long are financial records retained?",
            "How long are email messages kept?",
        )
        assert retriever.queries == list(trace.sub_questions)
        assert len(trace.model_invocations) == 2
        assert [r.chunk_id for r in result.packet.records] == [
            POLICY.chunk_id,
            EMAIL.chunk_id,
        ]
        assert result.answer.decision == "answer"
        assert result.answer.cited_evidence_ids == ("E1", "E2")
        decompose_prompt = provider.calls[0]["messages"]
        assert COMBINED in decompose_prompt[-1].content
        synthesis_prompt = provider.calls[1]["messages"][1].content
        assert "1. How long are financial records retained?" in synthesis_prompt
        assert COMBINED in synthesis_prompt
        assert len(trace.retrieval_metrics["sub_queries"]) == 2

    @pytest.mark.asyncio
    async def test_sub_questions_bounded(self) -> None:
        decomposition = _decomposition(*[f"Question {i} about email?" for i in range(6)])
        service, _, retriever = _service(
            [POLICY, EMAIL], [decomposition, SYNTHESIS], max_sub_questions=2
        )
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="decomposed"
        )
        assert len(result.trace.sub_questions) == 2
        assert len(retriever.queries) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad",
        [
            "not json",
            '{"sub_questions": "x"}',
            '{"sub_questions": []}',
            '{"sub_questions": [1]}',
            "[1]",
        ],
    )
    async def test_bad_decomposition_falls_back_to_question(self, bad: str) -> None:
        service, _, retriever = _service([POLICY, EMAIL], [bad, SYNTHESIS])
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="decomposed"
        )
        assert result.trace.sub_questions == (COMBINED,)
        assert result.trace.decomposition_error is not None
        assert retriever.queries == [COMBINED]
        assert len(result.trace.model_invocations) == 2
        assert {r.chunk_id for r in result.packet.records} == {
            POLICY.chunk_id,
            EMAIL.chunk_id,
        }

    @pytest.mark.asyncio
    async def test_no_evidence_for_any_sub_question_abstains(self) -> None:
        decomposition = _decomposition("Who painted the mural?", "When was it hung?")
        service, provider, _ = _service([POLICY], [decomposition])
        result = await service.answer(
            "Mural questions?", FILTER, CONTEXT, PROFILE, mode="decomposed"
        )
        assert result.answer.is_abstention is True
        assert len(provider.calls) == 1
        assert len(result.trace.model_invocations) == 1

    @pytest.mark.asyncio
    async def test_unauthorized_sub_retrieval_never_supplied(self) -> None:
        decomposition = _decomposition(
            "How long are financial records retained?",
            "When are merger records sealed?",
        )
        service, provider, _ = _service(
            [POLICY, SECRET], [decomposition, GOOD]
        )
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="decomposed"
        )
        evidence = provider.calls[1]["messages"][1].content.split("</evidence>")[0]
        assert "until 2030" not in evidence
        assert SECRET.chunk_id not in result.trace.supplied_chunk_ids

    @pytest.mark.asyncio
    async def test_abstained_sub_retrieval_not_merged(self) -> None:
        decomposition = _decomposition(
            "How long are financial records kept?", "When was email archived?"
        )
        service, provider, _ = _service([POLICY, EMAIL], [decomposition, GOOD])
        result = await service.answer(
            COMBINED, FILTER, CONTEXT, PROFILE, mode="decomposed",
            min_relevance_score=0.15,
        )
        sub_queries = result.trace.retrieval_metrics["sub_queries"]
        assert [q["abstained"] for q in sub_queries] == [False, True]
        assert [r.chunk_id for r in result.packet.records] == [POLICY.chunk_id]
        assert "two years" not in provider.calls[1]["messages"][1].content

    def test_max_sub_questions_validated(self) -> None:
        with pytest.raises(ValueError, match="max_sub_questions"):
            _service([POLICY], [GOOD], max_sub_questions=0)

"""Retrieval abstention must keep below-threshold chunks out of prompts."""

import json
import uuid
from typing import Any, Dict, List, Mapping, Sequence

import pytest

from rag_foundry.generation.models import EvidenceEntry, KnowledgeAuthority
from rag_foundry.generation.pipeline import GroundedQAPipeline, GroundedQARequest
from rag_foundry.model_gateway.adapters import MockDeterministicChatAdapter
from rag_foundry.model_gateway.gateway import ModelGateway
from rag_foundry.model_gateway.models import ChatMessage, ModelProfile
from rag_foundry.model_gateway.registry import InMemoryModelProfileRegistry
from rag_foundry.retrieval.models import (
    AbstentionResult,
    RankedChunk,
    RetrievalQuery,
    RetrievalResult,
)
from rag_foundry.retrieval.security import SecurityContext

WS = uuid.uuid4()
CTX = SecurityContext(
    user_id="analyst", allowed_workspaces=[WS], allowed_security_domains=["public"]
)
STRONG = "Financial records are retained for seven years."
WEAK = "The cafeteria menu rotates every two weeks."


def _chunk(text: str, score: float) -> RankedChunk:
    return RankedChunk(
        chunk_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        workspace_id=WS,
        text=text,
        score=score,
    )


STRONG_CHUNK = _chunk(STRONG, 0.9)
WEAK_CHUNK = _chunk(WEAK, 0.05)


class StubRetrieval:
    """Returns a strong hit for retention questions, else an abstention."""

    def __init__(self) -> None:
        self.queries: List[str] = []

    async def execute(
        self, query: RetrievalQuery, security_context: SecurityContext
    ) -> RetrievalResult:
        del security_context
        self.queries.append(query.query_text)
        if "retain" in query.query_text.lower():
            return RetrievalResult(
                query_text=query.query_text, ranked_chunks=[STRONG_CHUNK]
            )
        # Below threshold: the engine abstains but still returns its chunks.
        return RetrievalResult(
            query_text=query.query_text,
            ranked_chunks=[WEAK_CHUNK],
            abstention=AbstentionResult(
                abstained=True,
                reason="Highest score below threshold.",
                threshold=0.5,
                highest_score=0.05,
            ),
        )


class StubAssertions:
    """Returns one approved, chunkless curated assertion."""

    async def load_assertions(self, **_kw: Any) -> List[EvidenceEntry]:
        return [
            EvidenceEntry(
                evidence_id="A1",
                authority=KnowledgeAuthority.CURATED,
                text="Visitor badges expire after one day.",
                workspace_id=WS,
                security_domain="public",
                assertion_id=uuid.uuid4(),
                assertion_origin="curated",
                assertion_status="approved",
                confidence_score=1.0,
            )
        ]


async def _domains(
    _ws: uuid.UUID, ids: Sequence[uuid.UUID]
) -> Mapping[uuid.UUID, str]:
    return {cid: "public" for cid in ids}


async def _current(_ws: uuid.UUID, ids: Sequence[uuid.UUID]) -> set:
    return set(ids)


def _pipeline(
    prompts: List[str], **kw: Any
) -> GroundedQAPipeline:
    def responder(
        _p: ModelProfile, msgs: Sequence[ChatMessage], _j: bool
    ) -> str:
        prompts.append("\n".join(m.content for m in msgs))
        return json.dumps(
            {
                "answer": "Not enough evidence.",
                "claims": [],
                "limitations": ["Insufficient evidence."],
                "sufficient_evidence": False,
            }
        )

    gateway = ModelGateway(
        registry=InMemoryModelProfileRegistry(
            profiles=[
                ModelProfile(
                    profile_id="qa-local",
                    version="1.0.0",
                    task="chat_generation",
                    provider="mock",
                    model_name="mock",
                    status="approved",
                )
            ]
        ),
        adapters={"mock": MockDeterministicChatAdapter(responder=responder)},
    )
    return GroundedQAPipeline(
        retrieval_pipeline=StubRetrieval(),  # type: ignore[arg-type]
        model_gateway=gateway,
        chunk_domain_resolver=_domains,
        current_version_resolver=_current,
        **kw,
    )


def _request(**overrides: Any) -> GroundedQARequest:
    fields: Dict[str, Any] = {
        "workspace_id": WS,
        "model_profile_id": "qa-local",
        "min_relevance_score": 0.5,
    }
    fields.update(overrides)
    return GroundedQARequest(**fields)


@pytest.mark.asyncio
async def test_abstained_retrieval_chunks_dropped_when_assertions_exist() -> None:
    prompts: List[str] = []
    qa = _pipeline(prompts, assertion_loader=StubAssertions())
    await qa.answer(
        _request(question="What does the menu say?", qa_mode="curated_knowledge"),
        security_context=CTX,
    )
    assert len(prompts) == 1
    assert "Visitor badges" in prompts[0]
    assert WEAK not in prompts[0]


@pytest.mark.asyncio
async def test_abstained_sub_question_evidence_not_synthesized() -> None:
    prompts: List[str] = []
    qa = _pipeline(prompts)
    answer = await qa.answer(
        _request(
            question="How long are records retained? What is on the menu?",
            qa_mode="decomposed",
        ),
        security_context=CTX,
    )
    synthesis = [p for p in prompts if "Sub-Question Findings" in p]
    assert len(synthesis) == 1
    assert STRONG in synthesis[0]
    assert WEAK not in synthesis[0]
    traces = answer.execution_metrics["decomposition"]["sub_question_traces"]
    assert [t["abstained"] for t in traces][1] is True

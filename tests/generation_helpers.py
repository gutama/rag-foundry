"""Shared fixtures for grounded generation service tests."""

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from rag_foundry.generation.citations import (
    CitationValidator,
    InMemoryEvidenceResolver,
    ResolvedEvidence,
)
from rag_foundry.generation.gateway import ModelGateway
from rag_foundry.generation.profiles import ModelProfile, ModelProfileRegistry
from rag_foundry.generation.providers import (
    ScriptedChatProvider,
    scripted_provider_factory,
)
from rag_foundry.retrieval.models import RankedChunk, RetrievalQuery
from rag_foundry.retrieval.pipeline import RetrievalPipeline
from rag_foundry.retrieval.security import SecurityContext

PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
WS = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000002")

CONTEXT = SecurityContext(
    user_id="analyst",
    allowed_workspaces=[WS],
    allowed_security_domains=["finance", "public"],
)


@dataclass
class StoredChunk:
    """In-memory chunk with ACL metadata."""

    text: str
    domain: str = "finance"
    workspace_id: uuid.UUID = WS
    page: int = 1
    chunk_id: uuid.UUID = field(default_factory=uuid.uuid4)
    document_version_id: uuid.UUID = field(default_factory=uuid.uuid4)
    current: bool = True

    def resolved(self) -> ResolvedEvidence:
        return ResolvedEvidence(
            chunk_id=self.chunk_id,
            workspace_id=self.workspace_id,
            security_domain=self.domain,
            document_version_id=self.document_version_id,
            document_id=self.document_version_id,
            is_current_revision=self.current,
            page_numbers=(self.page,),
        )


class KeywordRetriever:
    """Lexical retriever with workspace and domain pre-filtering."""

    def __init__(self, chunks: Sequence[StoredChunk]) -> None:
        self.chunks = list(chunks)
        self.queries: List[str] = []

    async def retrieve(self, query: RetrievalQuery) -> List[RankedChunk]:
        self.queries.append(query.query_text)
        words = {w.strip("?.,").lower() for w in query.query_text.split()}
        words = {w for w in words if len(w) > 3}
        hits = []
        for chunk in self.chunks:
            if chunk.workspace_id != query.filter.workspace_id:
                continue
            if chunk.domain not in query.filter.security_domains:
                continue
            overlap = sum(1 for w in words if w in chunk.text.lower())
            if overlap:
                hits.append((overlap, str(chunk.chunk_id), chunk))
        hits.sort(key=lambda h: (-h[0], h[1]))
        return [
            RankedChunk(
                chunk_id=c.chunk_id,
                document_version_id=c.document_version_id,
                workspace_id=c.workspace_id,
                text=c.text,
                score=float(o),
                page_numbers=[c.page],
            )
            for o, _, c in hits[: query.top_k]
        ]


def chat_profile(**overrides: Any) -> ModelProfile:
    fields: Dict[str, Any] = {
        "profile_id": "balanced-local",
        "version": 1,
        "task": "chat_generation",
        "provider": "scripted",
        "model": "scripted-model",
        "data_handling_class": "confidential",
        "status": "approved",
    }
    fields.update(overrides)
    return ModelProfile(**fields)


def answer_json(
    answer: str,
    claims: Sequence[Dict[str, Any]],
    sufficient: Optional[bool] = True,
    limitations: Sequence[str] = (),
) -> str:
    payload: Dict[str, Any] = {
        "answer": answer,
        "claims": list(claims),
        "limitations": list(limitations),
    }
    if sufficient is not None:
        payload["sufficient_evidence"] = sufficient
    return json.dumps(payload)


def build_stack(
    chunks: Sequence[StoredChunk],
    script: Any,
    profiles: Optional[Sequence[ModelProfile]] = None,
):
    """Return (retriever, provider, gateway, pipeline, validator)."""
    retriever = KeywordRetriever(chunks)
    provider = ScriptedChatProvider(script)
    gateway = ModelGateway(
        registry=ModelProfileRegistry(profiles or [chat_profile()]),
        provider_factories={"scripted": scripted_provider_factory(provider)},
    )
    pipeline = RetrievalPipeline(lexical_retriever=retriever)
    validator = CitationValidator(
        InMemoryEvidenceResolver([c.resolved() for c in chunks])
    )
    return retriever, provider, gateway, pipeline, validator

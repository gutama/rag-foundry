"""GroundedQAPipeline authorization and revision revalidation (ADR-0005/0020)."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Mapping, Sequence

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from rag_foundry.db.models import Base, Document
from rag_foundry.generation.pipeline import GroundedQAPipeline, GroundedQARequest
from rag_foundry.model_gateway.adapters import MockDeterministicChatAdapter
from rag_foundry.model_gateway.gateway import ModelGateway
from rag_foundry.model_gateway.models import ChatMessage, ModelProfile
from rag_foundry.model_gateway.registry import InMemoryModelProfileRegistry
from rag_foundry.retrieval.lexical import LexicalRecord, LexicalRetriever
from rag_foundry.retrieval.pipeline import RetrievalPipeline
from rag_foundry.retrieval.security import SecurityContext
from tests.provenance_helpers import lexical_provenance

WS = uuid.uuid4()
DOC_VERSION = uuid.uuid4()
CHUNK = uuid.uuid4()
TEXT = "Backup archives must be encrypted using AES-256 and verified quarterly."
QUESTION = "How must backup archives be encrypted?"
CTX = SecurityContext(
    user_id="analyst",
    allowed_workspaces=[WS],
    allowed_security_domains=["security"],
)


def _answer_json() -> str:
    return json.dumps(
        {
            "answer": "Backup archives must be encrypted using AES-256 [E1].",
            "claims": [
                {
                    "text": "Backup archives must be encrypted using AES-256.",
                    "evidence_ids": ["E1"],
                }
            ],
            "limitations": [],
            "sufficient_evidence": True,
        }
    )


async def _setup(
    domain: str = "security",
) -> tuple[LexicalRetriever, ModelGateway, List[Sequence[ChatMessage]]]:
    lex = LexicalRetriever()
    await lex.index_records(
        [
            LexicalRecord(
                chunk_id=CHUNK,
                document_version_id=DOC_VERSION,
                workspace_id=WS,
                text=TEXT,
                security_domain=domain,
            )
        ]
    )
    calls: List[Sequence[ChatMessage]] = []

    def responder(_p: ModelProfile, msgs: Sequence[ChatMessage], _j: bool) -> str:
        calls.append(msgs)
        return _answer_json()

    registry = InMemoryModelProfileRegistry(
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
    )
    gateway = ModelGateway(
        registry=registry,
        adapters={"mock": MockDeterministicChatAdapter(responder=responder)},
    )
    return lex, gateway, calls


def _request(**overrides: Any) -> GroundedQARequest:
    fields: Dict[str, Any] = {
        "question": QUESTION,
        "workspace_id": WS,
        "model_profile_id": "qa-local",
        "enable_dense": False,
        "enable_expansion": False,
    }
    fields.update(overrides)
    return GroundedQARequest(**fields)


@pytest.mark.asyncio
async def test_provenance_source_required() -> None:
    lex, gateway, _ = await _setup()
    with pytest.raises(ValueError, match="chunk_domain_resolver"):
        GroundedQAPipeline(
            retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
            model_gateway=gateway,
        )
    with pytest.raises(ValueError, match="current_version_resolver"):
        GroundedQAPipeline(
            retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
            model_gateway=gateway,
            chunk_domain_resolver=lexical_provenance(lex)["chunk_domain_resolver"],
        )


@pytest.mark.asyncio
async def test_baseline_answer() -> None:
    lex, gateway, calls = await _setup()
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **lexical_provenance(lex),
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert answer.abstained is False
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_unresolved_chunk_domain_is_never_supplied() -> None:
    lex, gateway, calls = await _setup()

    async def no_domains(
        _ws: uuid.UUID, _ids: Sequence[uuid.UUID]
    ) -> Mapping[uuid.UUID, str]:
        return {}

    provenance = lexical_provenance(lex)
    provenance["chunk_domain_resolver"] = no_domains
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **provenance,
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert answer.abstained is True
    assert calls == []


@pytest.mark.asyncio
async def test_unauthorized_resolved_domain_is_never_supplied() -> None:
    lex, gateway, calls = await _setup()

    async def legal(
        _ws: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> Mapping[uuid.UUID, str]:
        return {cid: "legal" for cid in ids}

    provenance = lexical_provenance(lex)
    provenance["chunk_domain_resolver"] = legal
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **provenance,
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert answer.abstained is True
    assert calls == []


@pytest.mark.asyncio
async def test_superseded_revision_is_never_supplied() -> None:
    lex, gateway, calls = await _setup()
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **lexical_provenance(lex, superseded={DOC_VERSION}),
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert answer.abstained is True
    assert calls == []


@pytest.mark.asyncio
async def test_chunk_deleted_after_retrieval_rejects_citation() -> None:
    lex, gateway, calls = await _setup()
    provenance = lexical_provenance(lex)
    lookups = 0
    inner = provenance["chunk_domain_resolver"]

    async def deleting(
        ws: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> Mapping[uuid.UUID, str]:
        nonlocal lookups
        lookups += 1
        result = await inner(ws, ids)
        lex._records.pop(CHUNK, None)  # deleted once retrieval saw it
        return result

    provenance["chunk_domain_resolver"] = deleting
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **provenance,
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert len(calls) == 1
    assert lookups == 2
    assert answer.abstained is True
    assert answer.citations == ()


@pytest.mark.asyncio
async def test_domain_revoked_after_retrieval_rejects_citation() -> None:
    lex, gateway, calls = await _setup()
    provenance = lexical_provenance(lex)
    inner = provenance["chunk_domain_resolver"]

    async def reclassifying(
        ws: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> Mapping[uuid.UUID, str]:
        result = await inner(ws, ids)
        lex._records[CHUNK] = lex._records[CHUNK].model_copy(
            update={"security_domain": "legal"}
        )
        return result

    provenance["chunk_domain_resolver"] = reclassifying
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **provenance,
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert len(calls) == 1
    assert answer.abstained is True
    report = answer.validation_report
    assert report is not None and report.unauthorized_citation_ids


@pytest.mark.asyncio
async def test_revision_superseded_after_retrieval_rejects_citation() -> None:
    lex, gateway, calls = await _setup()
    provenance = lexical_provenance(lex)
    checks = 0

    async def superseding(
        _ws: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> set:
        nonlocal checks
        checks += 1
        return set(ids) if checks == 1 else set()

    provenance["current_version_resolver"] = superseding
    qa = GroundedQAPipeline(
        retrieval_pipeline=RetrievalPipeline(lexical_retriever=lex),
        model_gateway=gateway,
        **provenance,
    )
    answer = await qa.answer(_request(), security_context=CTX)
    assert len(calls) == 1
    assert answer.abstained is True
    report = answer.validation_report
    assert report is not None and report.superseded_citation_ids == ("E1",)


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_load_current_document_versions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from rag_foundry.generation.context import load_current_document_versions

    logical = uuid.uuid4()
    old, new, single, foreign = (uuid.uuid4() for _ in range(4))
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def doc(version_id: uuid.UUID, logical_id: uuid.UUID, days: int, ws: uuid.UUID) -> Document:
        return Document(
            id=version_id,
            document_id=logical_id,
            workspace_id=ws,
            title="Policy",
            mime_type="application/pdf",
            checksum="a" * 64,
            parser_name="native_pdf",
            parser_version="1.0",
            semantic_profile_id=uuid.uuid4(),
            created_at=base + timedelta(days=days),
        )

    async with session_factory() as session:
        session.add_all(
            [
                doc(old, logical, 0, WS),
                doc(new, logical, 5, WS),
                doc(single, uuid.uuid4(), 1, WS),
                doc(foreign, uuid.uuid4(), 1, uuid.uuid4()),
            ]
        )
        await session.commit()

    current = await load_current_document_versions(
        session_factory, WS, [old, new, single, foreign]
    )
    assert current == {new, single}
    assert await load_current_document_versions(session_factory, WS, []) == set()

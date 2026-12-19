"""Tests for post-generation citation validation (ADR-0020, ADR-0013)."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence

import pytest
from pydantic import ValidationError

from rag_foundry.assertions.models import SemanticAssertion
from rag_foundry.db.models import Chunk, Document
from rag_foundry.generation.answers import AnswerClaim
from rag_foundry.generation.citations import (
    CitationPolicy,
    CitationValidator,
    DatabaseEvidenceResolver,
    InMemoryEvidenceResolver,
    LexicalSupportScorer,
    ResolvedEvidence,
)
from rag_foundry.generation.formatting import EvidenceFormatter, EvidencePacket
from rag_foundry.retrieval.models import EvidenceItem
from rag_foundry.retrieval.security import SecurityContext

PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
WS = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000002")
DOC = uuid.UUID("00000000-0000-0000-0000-00000000d001")
SUBJECT = uuid.UUID("00000000-0000-0000-0000-00000000e001")
RETAINS = "https://ex.org/onto#retentionPeriod"

POLICY_TEXT = (
    "Financial records are retained for seven years after the fiscal "
    "year closes."
)


def _cid(n: int) -> uuid.UUID:
    return uuid.UUID(int=0xC000 + n)


def _resolved(n: int, **overrides: Any) -> ResolvedEvidence:
    fields: Dict[str, Any] = {
        "chunk_id": _cid(n),
        "workspace_id": WS,
        "security_domain": "finance",
        "document_version_id": uuid.UUID(int=0xD100 + n),
        "document_id": DOC,
        "is_current_revision": True,
        "page_numbers": (n,),
    }
    fields.update(overrides)
    return ResolvedEvidence(**fields)


def _item(n: int, text: str = POLICY_TEXT, pages: Sequence[int] = ()) -> EvidenceItem:
    return EvidenceItem(
        chunk_id=_cid(n),
        document_id=uuid.UUID(int=0xD100 + n),
        document_title="Records Policy",
        snippet=text,
        confidence_score=0.9,
        page_numbers=list(pages or [n]),
        attribution_tag=f"[Doc: Records Policy, p.{n}]",
    )


def _assertion(n: int, **overrides: Any) -> SemanticAssertion:
    fields: Dict[str, Any] = {
        "id": uuid.UUID(int=0xA000 + n),
        "workspace_id": WS,
        "semantic_profile_id": PROFILE,
        "subject_entity_id": SUBJECT,
        "property_uri": RETAINS,
        "literal_value": "7 years",
        "source_chunk_ids": [_cid(1)],
        "origin": "curated",
        "extraction_method": "steward",
        "confidence": 1.0,
        "status": "approved",
    }
    fields.update(overrides)
    return SemanticAssertion(**fields)


LABELS = {str(SUBJECT): "Financial records", RETAINS: "retention period"}

CONTEXT = SecurityContext(
    user_id="analyst",
    allowed_workspaces=[WS],
    allowed_security_domains=["finance", "public"],
)


class CountingResolver(InMemoryEvidenceResolver):
    """In-memory resolver that records its calls."""

    def __init__(self, records: Sequence[ResolvedEvidence]) -> None:
        super().__init__(records)
        self.calls: List[List[uuid.UUID]] = []

    async def resolve(self, chunk_ids):
        self.calls.append(list(chunk_ids))
        return await super().resolve(chunk_ids)


def _packet(items=(), assertions=()) -> EvidencePacket:
    return EvidenceFormatter().build_packet(
        PROFILE, evidence_items=list(items), assertions=list(assertions),
        labels=LABELS,
    )


def _validator(resolved: Sequence[ResolvedEvidence] = ()) -> CitationValidator:
    return CitationValidator(InMemoryEvidenceResolver(list(resolved)))


SUPPORTED_TEXT = "Financial records are retained for seven years."


class TestDocumentCitations:
    """Citations to retrieved document chunks."""

    @pytest.mark.asyncio
    async def test_supported_claim(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",))],
            _packet([_item(1)]),
            CONTEXT,
        )
        claim = report.claims[0]
        assert claim.status == "supported"
        assert claim.origin == "document"
        assert report.issues == ()
        assert report.has_invalid_citations is False
        assert len(report.supported_claims) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_id", ["E99", "doc-7"])
    async def test_unsupplied_ids_rejected(self, bad_id: str) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1", bad_id))],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.claims[0].status == "rejected"
        assert [(i.evidence_id, i.code) for i in report.issues] == [
            (bad_id, "unsupplied")
        ]
        assert report.invalid_evidence_ids == (bad_id,)
        assert report.has_invalid_citations is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "resolved,code",
        [
            (_resolved(1, security_domain="hr"), "unauthorized"),
            (_resolved(1, workspace_id=OTHER_WS), "unauthorized"),
            (_resolved(1, is_current_revision=False), "superseded"),
            (_resolved(1, page_numbers=(9,)), "unresolvable"),
        ],
    )
    async def test_revalidation_failures_rejected(
        self, resolved: ResolvedEvidence, code: str
    ) -> None:
        report = await _validator([resolved]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",))],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.claims[0].status == "rejected"
        assert report.issues[0].code == code
        assert report.issues[0].message in report.claims[0].validation_notes

    @pytest.mark.asyncio
    async def test_deleted_chunk_unresolvable(self) -> None:
        report = await _validator([]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",))],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.issues[0].code == "unresolvable"
        assert report.claims[0].status == "rejected"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "text",
        [
            "Financial records are retained for ten years.",
            "Financial records are retained for 12 years.",
            "The chief executive resigned in March.",
        ],
    )
    async def test_unsupported_claims(self, text: str) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=text, evidence_ids=("E1",))],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.claims[0].status == "unsupported"
        assert report.issues[0].code == "insufficient_support"
        assert report.has_invalid_citations is False

    @pytest.mark.asyncio
    async def test_claim_without_citation_unsupported(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT)], _packet([_item(1)]), CONTEXT
        )
        assert report.claims[0].status == "unsupported"
        assert report.issues[0].code == "no_citation"
        assert report.issues[0].evidence_id is None

    @pytest.mark.asyncio
    async def test_resolver_called_once_with_sorted_unique_ids(self) -> None:
        resolver = CountingResolver([_resolved(1), _resolved(2)])
        validator = CitationValidator(resolver)
        await validator.validate(
            [
                AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E2", "E1")),
                AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",)),
            ],
            _packet([_item(1), _item(2)], [_assertion(1)]),
            CONTEXT,
        )
        assert resolver.calls == [[_cid(1), _cid(2)]]

    @pytest.mark.asyncio
    async def test_counts_and_ordering(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [
                AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",)),
                AnswerClaim(text="Unrelated statement here.", evidence_ids=("E1",)),
                AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E7",)),
            ],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert [c.status for c in report.claims] == [
            "supported",
            "unsupported",
            "rejected",
        ]
        assert [i.claim_index for i in report.issues] == [2, 3]
        assert len(report.unsupported_claims) == 1
        assert len(report.rejected_claims) == 1


class TestKnowledgeOrigin:
    """Curated versus extracted integrity (ADR-0013)."""

    CURATED_CLAIM = "The financial records retention period is 7 years."

    @pytest.mark.asyncio
    async def test_curated_claim_citing_curated_assertion(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [
                AnswerClaim(
                    text=self.CURATED_CLAIM, evidence_ids=("E1",), origin="curated"
                )
            ],
            _packet(assertions=[_assertion(1)]),
            CONTEXT,
        )
        assert report.claims[0].status == "supported"
        assert report.claims[0].origin == "curated"

    @pytest.mark.asyncio
    async def test_curated_claim_citing_extracted_rejected(self) -> None:
        extracted = _assertion(
            2, origin="extracted", status="candidate", extraction_method="llm",
            confidence=0.6,
        )
        report = await _validator([_resolved(1)]).validate(
            [
                AnswerClaim(
                    text=self.CURATED_CLAIM, evidence_ids=("E1",), origin="curated"
                )
            ],
            _packet(assertions=[extracted]),
            CONTEXT,
        )
        assert report.claims[0].status == "rejected"
        assert report.issues[0].code == "origin_misrepresented"

    @pytest.mark.asyncio
    async def test_curated_claim_citing_only_documents_rejected(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",), origin="curated")],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.issues[0].code == "origin_misrepresented"

    @pytest.mark.asyncio
    async def test_document_claim_citing_extracted_relabelled(self) -> None:
        extracted = _assertion(
            2, origin="extracted", status="candidate", extraction_method="llm",
            confidence=0.6,
        )
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=self.CURATED_CLAIM, evidence_ids=("E1",))],
            _packet(assertions=[extracted]),
            CONTEXT,
        )
        assert report.claims[0].status == "supported"
        assert report.claims[0].origin == "extracted"

    @pytest.mark.asyncio
    async def test_extracted_claim_on_documents_relabelled_document(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=SUPPORTED_TEXT, evidence_ids=("E1",), origin="extracted")],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.claims[0].origin == "document"

    @pytest.mark.asyncio
    async def test_assertion_in_unauthorized_workspace(self) -> None:
        report = await _validator([_resolved(1)]).validate(
            [AnswerClaim(text=self.CURATED_CLAIM, evidence_ids=("E1",), origin="curated")],
            _packet(assertions=[_assertion(1, workspace_id=OTHER_WS)]),
            CONTEXT,
        )
        assert report.issues[0].code == "unauthorized"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "resolved,code",
        [
            ([_resolved(1, security_domain="hr")], "unauthorized"),
            ([], "unresolvable"),
        ],
    )
    async def test_assertion_source_chunks_revalidated(
        self, resolved: List[ResolvedEvidence], code: str
    ) -> None:
        report = await _validator(resolved).validate(
            [AnswerClaim(text=self.CURATED_CLAIM, evidence_ids=("E1",), origin="curated")],
            _packet(assertions=[_assertion(1)]),
            CONTEXT,
        )
        assert report.issues[0].code == code
        assert report.claims[0].status == "rejected"


class TestLexicalSupportScorer:
    """Lexical support heuristic."""

    def test_full_overlap(self) -> None:
        scorer = LexicalSupportScorer()
        assert scorer.score(SUPPORTED_TEXT, [POLICY_TEXT]) == pytest.approx(1.0)

    def test_missing_number_zeroes_score(self) -> None:
        scorer = LexicalSupportScorer()
        assert scorer.score("Kept for 12 years.", ["Kept for 7 years."]) == 0.0
        assert scorer.score("Kept for 7 years.", ["Kept for 7 years."]) == 1.0
        assert scorer.score("Kept for 2,500 days.", ["kept 2,500 days"]) == 1.0

    def test_inflections_match(self) -> None:
        scorer = LexicalSupportScorer()
        assert scorer.score("records retained", ["record retains"]) == 1.0

    def test_empty_inputs(self) -> None:
        scorer = LexicalSupportScorer()
        assert scorer.score("the and of", [POLICY_TEXT]) == 0.0
        assert scorer.score(SUPPORTED_TEXT, []) == 0.0

    def test_partial_overlap(self) -> None:
        scorer = LexicalSupportScorer()
        score = scorer.score("financial audit records", [POLICY_TEXT])
        assert score == pytest.approx(2 / 3)


class TestPolicy:
    """Citation policy."""

    def test_bounds(self) -> None:
        with pytest.raises(ValidationError):
            CitationPolicy(min_support_score=1.5)

    @pytest.mark.asyncio
    async def test_threshold_applied(self) -> None:
        validator = CitationValidator(
            InMemoryEvidenceResolver([_resolved(1)]),
            policy=CitationPolicy(min_support_score=0.9),
        )
        report = await validator.validate(
            [AnswerClaim(text="financial audit records", evidence_ids=("E1",))],
            _packet([_item(1)]),
            CONTEXT,
        )
        assert report.claims[0].status == "unsupported"


class TestDatabaseEvidenceResolver:
    """DB-backed resolution with current-revision detection."""

    @pytest.mark.asyncio
    async def test_resolves_chunks_and_revisions(self, session_factory) -> None:
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        old = Document(
            id=uuid.uuid4(), document_id=DOC, workspace_id=WS,
            title="Policy v1", mime_type="application/pdf", checksum="a" * 64,
            parser_name="native", parser_version="1",
            semantic_profile_id=PROFILE, created_at=now - timedelta(days=30),
        )
        new = Document(
            id=uuid.uuid4(), document_id=DOC, workspace_id=WS,
            title="Policy v2", mime_type="application/pdf", checksum="b" * 64,
            parser_name="native", parser_version="1",
            semantic_profile_id=PROFILE, created_at=now,
        )

        def chunk(doc: Document, n: int, domain: str) -> Chunk:
            return Chunk(
                id=_cid(n), document_version_id=doc.id, workspace_id=WS,
                chunk_index=n, text=POLICY_TEXT, page_numbers=[2, 3],
                security_domain=domain, checksum="c" * 64,
                chunker_name="structural", chunker_version="1",
                semantic_profile_id=PROFILE,
            )

        async with session_factory() as session:
            session.add_all([old, new])
            await session.flush()
            session.add_all([chunk(old, 1, "finance"), chunk(new, 2, "public")])
            await session.commit()

        async with session_factory() as session:
            resolver = DatabaseEvidenceResolver(session)
            resolved = await resolver.resolve([_cid(1), _cid(2), _cid(3)])
            assert await resolver.resolve([]) == {}

        assert set(resolved) == {_cid(1), _cid(2)}
        assert resolved[_cid(1)].is_current_revision is False
        assert resolved[_cid(2)].is_current_revision is True
        assert resolved[_cid(1)].document_version_id == old.id
        assert resolved[_cid(2)].security_domain == "public"
        assert resolved[_cid(2)].document_id == DOC
        assert resolved[_cid(2)].page_numbers == (2, 3)
        assert resolved[_cid(2)].workspace_id == WS

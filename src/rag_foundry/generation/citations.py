"""Post-generation citation validation (ADR-0020, ADR-0013, ADR-0005).

For every claim the validator checks that each cited evidence id:

1. was supplied to the model in the ``EvidencePacket``;
2. still resolves to a source chunk (deleted evidence cannot be cited) on
   the cited pages;
3. is still authorized for the caller's ``SecurityContext`` (workspace and
   security domain are rechecked after generation);
4. comes from the current revision of its document;

and that the cited text supports the claim. Claims presenting extracted or
document evidence as curated knowledge are rejected; every other claim's
origin label is derived from the evidence it actually cites.

A claim with any invalid citation is ``rejected``; a claim without
citations or without sufficient support is ``unsupported``.
"""

import re
import uuid
from typing import (
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rag_foundry.db.models import Chunk, Document
from rag_foundry.generation.answers import AnswerClaim, KnowledgeOrigin
from rag_foundry.generation.formatting import EvidencePacket, EvidenceRecord
from rag_foundry.retrieval.security import SecurityContext

IssueCode = Literal[
    "unsupplied",
    "unresolvable",
    "unauthorized",
    "superseded",
    "origin_misrepresented",
    "no_citation",
    "insufficient_support",
]

REJECTING_CODES = frozenset(
    {
        "unsupplied",
        "unresolvable",
        "unauthorized",
        "superseded",
        "origin_misrepresented",
    }
)
INVALID_CITATION_CODES = frozenset(
    {"unsupplied", "unresolvable", "unauthorized", "superseded"}
)


class ResolvedEvidence(BaseModel):
    """Current state of a source chunk, looked up after generation."""

    model_config = ConfigDict(frozen=True)

    chunk_id: uuid.UUID
    workspace_id: uuid.UUID
    security_domain: str
    document_version_id: uuid.UUID
    document_id: uuid.UUID = Field(description="Logical document id")
    is_current_revision: bool = Field(
        description="Whether the chunk's version is the latest one"
    )
    page_numbers: Tuple[int, ...] = Field(default=())


@runtime_checkable
class EvidenceResolver(Protocol):
    """Looks up the current state of source chunks."""

    async def resolve(
        self, chunk_ids: Sequence[uuid.UUID]
    ) -> Dict[uuid.UUID, ResolvedEvidence]:
        """Return resolved evidence for the chunk ids that still exist."""
        ...


class InMemoryEvidenceResolver:
    """Resolver over a fixed set of records (tests, offline evaluation)."""

    def __init__(self, records: Iterable[ResolvedEvidence] = ()) -> None:
        """Initialize the resolver.

        Args:
            records: Known chunk states.
        """
        self._records = {r.chunk_id: r for r in records}

    async def resolve(
        self, chunk_ids: Sequence[uuid.UUID]
    ) -> Dict[uuid.UUID, ResolvedEvidence]:
        """Return the known records among the requested ids.

        Args:
            chunk_ids: Chunk ids to look up.

        Returns:
            Records keyed by chunk id; missing ids are omitted.
        """
        return {
            cid: self._records[cid] for cid in chunk_ids if cid in self._records
        }


class DatabaseEvidenceResolver:
    """Resolver backed by the ``chunks`` and ``documents`` tables.

    A document version is current when no other version of the same logical
    document in the same workspace was created after it.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Initialize the resolver.

        Args:
            session: SQLAlchemy async session.
        """
        self.session = session

    async def resolve(
        self, chunk_ids: Sequence[uuid.UUID]
    ) -> Dict[uuid.UUID, ResolvedEvidence]:
        """Look up chunks and whether their document version is current.

        Args:
            chunk_ids: Chunk ids to look up.

        Returns:
            Resolved evidence keyed by chunk id; missing ids are omitted.
        """
        if not chunk_ids:
            return {}
        rows = (
            await self.session.execute(
                select(Chunk, Document)
                .join(Document, Chunk.document_version_id == Document.id)
                .where(Chunk.id.in_(list(chunk_ids)))
            )
        ).all()
        if not rows:
            return {}

        logical_ids = sorted({doc.document_id for _, doc in rows})
        versions = (
            await self.session.execute(
                select(
                    Document.id,
                    Document.document_id,
                    Document.workspace_id,
                    Document.created_at,
                ).where(Document.document_id.in_(logical_ids))
            )
        ).all()
        latest: Dict[Tuple[uuid.UUID, uuid.UUID], Tuple[object, str]] = {}
        latest_id: Dict[Tuple[uuid.UUID, uuid.UUID], uuid.UUID] = {}
        for version_id, logical_id, workspace_id, created_at in versions:
            key = (workspace_id, logical_id)
            rank = (created_at.replace(tzinfo=None), str(version_id))
            if key not in latest or rank > latest[key]:
                latest[key] = rank
                latest_id[key] = version_id

        resolved: Dict[uuid.UUID, ResolvedEvidence] = {}
        for chunk, doc in rows:
            key = (doc.workspace_id, doc.document_id)
            resolved[chunk.id] = ResolvedEvidence(
                chunk_id=chunk.id,
                workspace_id=chunk.workspace_id,
                security_domain=chunk.security_domain,
                document_version_id=doc.id,
                document_id=doc.document_id,
                is_current_revision=latest_id.get(key) == doc.id,
                page_numbers=tuple(chunk.page_numbers or ()),
            )
        return resolved


@runtime_checkable
class SupportScorer(Protocol):
    """Scores how well evidence texts support a claim, in [0, 1]."""

    def score(self, claim_text: str, evidence_texts: Sequence[str]) -> float:
        """Return a support score."""
        ...


_TOKEN = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)*")
_STOPWORDS = frozenset(
    "a an the and or but of to in on at by for from with as is are was were "
    "be been being it its this that these those there their they them he "
    "she his her we our you your i not no do does did has have had will "
    "shall would should can could may might must than then so such into "
    "over under after before about also any all each per via which who whom "
    "what when where why how".split()
)
_NUMBER_WORDS = frozenset(
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty "
    "thirty forty fifty sixty seventy eighty ninety hundred thousand "
    "million billion trillion half quarter double triple".split()
)


def _stem(token: str) -> str:
    """Strip a common inflection from longer alphabetic tokens."""
    if len(token) > 4 and token.isalpha():
        for suffix in ("ing", "ed", "s"):
            if token.endswith(suffix) and len(token) - len(suffix) >= 3:
                return token[: -len(suffix)]
    return token


def _content_tokens(text: str) -> List[str]:
    """Return stemmed, stopword-free tokens of a text."""
    return [
        _stem(tok)
        for tok in _TOKEN.findall(text.lower())
        if tok not in _STOPWORDS
    ]


def _is_critical(token: str) -> bool:
    """Numbers and number words must appear in the evidence verbatim."""
    return any(ch.isdigit() for ch in token) or token in _NUMBER_WORDS


class LexicalSupportScorer:
    """Content-token overlap with strict matching of numbers.

    The score is the share of the claim's content tokens found in the
    evidence. Any number or number word in the claim that the evidence does
    not contain zeroes the score, so changed figures fail validation.
    """

    def score(self, claim_text: str, evidence_texts: Sequence[str]) -> float:
        """Score claim support.

        Args:
            claim_text: Claim to check.
            evidence_texts: Texts of the cited evidence.

        Returns:
            Support score in [0, 1].
        """
        claim_tokens = _content_tokens(claim_text)
        if not claim_tokens or not evidence_texts:
            return 0.0
        evidence: Set[str] = set()
        for text in evidence_texts:
            evidence.update(_content_tokens(text))
        if any(_is_critical(t) and t not in evidence for t in claim_tokens):
            return 0.0
        matched = sum(1 for t in claim_tokens if t in evidence)
        return matched / len(claim_tokens)


class CitationPolicy(BaseModel):
    """Thresholds for citation validation."""

    model_config = ConfigDict(frozen=True)

    min_support_score: float = Field(
        default=0.6, ge=0.0, le=1.0, description="Minimum support score"
    )


class CitationIssue(BaseModel):
    """One problem found while validating a claim."""

    model_config = ConfigDict(frozen=True)

    claim_index: int = Field(ge=1, description="1-based claim position")
    evidence_id: Optional[str] = Field(default=None)
    code: IssueCode
    message: str


class CitationReport(BaseModel):
    """Validated claims and the issues found."""

    model_config = ConfigDict(frozen=True)

    claims: Tuple[AnswerClaim, ...] = Field(default=())
    issues: Tuple[CitationIssue, ...] = Field(default=())

    def _with_status(self, status: str) -> Tuple[AnswerClaim, ...]:
        return tuple(c for c in self.claims if c.status == status)

    @property
    def supported_claims(self) -> Tuple[AnswerClaim, ...]:
        """Claims validated as supported."""
        return self._with_status("supported")

    @property
    def unsupported_claims(self) -> Tuple[AnswerClaim, ...]:
        """Claims lacking citations or support."""
        return self._with_status("unsupported")

    @property
    def rejected_claims(self) -> Tuple[AnswerClaim, ...]:
        """Claims with invalid citations or misrepresented origin."""
        return self._with_status("rejected")

    @property
    def invalid_evidence_ids(self) -> Tuple[str, ...]:
        """Evidence ids that failed existence, access or revision checks."""
        ids = [
            i.evidence_id
            for i in self.issues
            if i.code in INVALID_CITATION_CODES and i.evidence_id is not None
        ]
        return tuple(dict.fromkeys(ids))

    @property
    def has_invalid_citations(self) -> bool:
        """Whether any citation identifier was invalid."""
        return bool(self.invalid_evidence_ids)


def _derived_origin(records: Sequence[EvidenceRecord]) -> KnowledgeOrigin:
    """Derive a claim's origin from the evidence it cites."""
    origins = {r.origin for r in records}
    if "extracted" in origins:
        return "extracted"
    if "curated" in origins:
        return "curated"
    return "document"


class CitationValidator:
    """Validates claim citations against supplied and current evidence."""

    def __init__(
        self,
        resolver: EvidenceResolver,
        scorer: Optional[SupportScorer] = None,
        policy: Optional[CitationPolicy] = None,
    ) -> None:
        """Initialize the validator.

        Args:
            resolver: Looks up current chunk state (required: fail closed).
            scorer: Support scorer; lexical overlap if omitted.
            policy: Thresholds; defaults if omitted.
        """
        self.resolver = resolver
        self.scorer = scorer or LexicalSupportScorer()
        self.policy = policy or CitationPolicy()

    async def validate(
        self,
        claims: Sequence[AnswerClaim],
        packet: EvidencePacket,
        security_context: SecurityContext,
    ) -> CitationReport:
        """Validate claims and set their status and origin.

        Args:
            claims: Claims parsed from the model output.
            packet: Evidence supplied to the model.
            security_context: Caller whose access is rechecked.

        Returns:
            Report with updated claims and issues.
        """
        chunk_ids: Set[uuid.UUID] = set()
        for claim in claims:
            for eid in claim.evidence_ids:
                record = packet.get(eid)
                if record is None:
                    continue
                if record.chunk_id is not None:
                    chunk_ids.add(record.chunk_id)
                chunk_ids.update(record.source_chunk_ids)
        resolved = (
            await self.resolver.resolve(sorted(chunk_ids)) if chunk_ids else {}
        )

        validated: List[AnswerClaim] = []
        issues: List[CitationIssue] = []
        for index, claim in enumerate(claims, start=1):
            claim_issues = self._check_claim(
                index, claim, packet, resolved, security_context
            )
            issues.extend(claim_issues)
            codes = {i.code for i in claim_issues}
            if codes & REJECTING_CODES:
                status = "rejected"
            elif codes:
                status = "unsupported"
            else:
                status = "supported"
            records = [
                r for r in map(packet.get, claim.evidence_ids) if r is not None
            ]
            origin = _derived_origin(records) if records else claim.origin
            if "origin_misrepresented" in codes:
                origin = claim.origin
            validated.append(
                claim.model_copy(
                    update={
                        "status": status,
                        "origin": origin,
                        "validation_notes": tuple(
                            i.message for i in claim_issues
                        ),
                    }
                )
            )
        return CitationReport(claims=tuple(validated), issues=tuple(issues))

    def _check_access(
        self,
        evidence: ResolvedEvidence,
        context: SecurityContext,
    ) -> bool:
        """Recheck workspace and domain access to a chunk."""
        return context.can_access_workspace(
            evidence.workspace_id
        ) and context.can_access_domain(evidence.security_domain)

    def _check_record(
        self,
        record: EvidenceRecord,
        resolved: Mapping[uuid.UUID, ResolvedEvidence],
        context: SecurityContext,
    ) -> Optional[Tuple[IssueCode, str]]:
        """Return the first problem with one supplied record, if any."""
        eid = record.evidence_id
        if record.workspace_id is not None and not context.can_access_workspace(
            record.workspace_id
        ):
            return "unauthorized", f"{eid}: evidence workspace not authorized."
        if record.chunk_id is not None:
            chunk = resolved.get(record.chunk_id)
            if chunk is None:
                return "unresolvable", f"{eid}: source chunk no longer exists."
            if not self._check_access(chunk, context):
                return "unauthorized", f"{eid}: source chunk not authorized."
            if not chunk.is_current_revision:
                return (
                    "superseded",
                    f"{eid}: cites a superseded document revision.",
                )
            if not set(record.page_numbers) <= set(chunk.page_numbers):
                return (
                    "unresolvable",
                    f"{eid}: cited pages do not match the source chunk.",
                )
        for source_id in record.source_chunk_ids:
            source = resolved.get(source_id)
            if source is None:
                return (
                    "unresolvable",
                    f"{eid}: assertion provenance chunk no longer exists.",
                )
            if not self._check_access(source, context):
                return (
                    "unauthorized",
                    f"{eid}: assertion provenance chunk not authorized.",
                )
        return None

    def _check_claim(
        self,
        index: int,
        claim: AnswerClaim,
        packet: EvidencePacket,
        resolved: Mapping[uuid.UUID, ResolvedEvidence],
        context: SecurityContext,
    ) -> List[CitationIssue]:
        """Return the issues of one claim."""
        if not claim.evidence_ids:
            return [
                CitationIssue(
                    claim_index=index,
                    code="no_citation",
                    message="Claim cites no evidence.",
                )
            ]

        issues: List[CitationIssue] = []
        records: List[EvidenceRecord] = []
        for eid in claim.evidence_ids:
            record = packet.get(eid)
            if record is None:
                issues.append(
                    CitationIssue(
                        claim_index=index,
                        evidence_id=eid,
                        code="unsupplied",
                        message=f"{eid}: evidence id was not supplied.",
                    )
                )
                continue
            problem = self._check_record(record, resolved, context)
            if problem is not None:
                code, message = problem
                issues.append(
                    CitationIssue(
                        claim_index=index,
                        evidence_id=eid,
                        code=code,
                        message=message,
                    )
                )
                continue
            records.append(record)
        if issues:
            return issues

        origins = {r.origin for r in records}
        if claim.origin == "curated" and (
            "curated" not in origins or "extracted" in origins
        ):
            return [
                CitationIssue(
                    claim_index=index,
                    code="origin_misrepresented",
                    message=(
                        "Claim is presented as curated knowledge but its "
                        "evidence is not exclusively curated."
                    ),
                )
            ]

        support = self.scorer.score(claim.text, [r.text for r in records])
        if support < self.policy.min_support_score:
            return [
                CitationIssue(
                    claim_index=index,
                    code="insufficient_support",
                    message=(
                        f"Cited evidence does not support the claim "
                        f"(support {support:.2f} < "
                        f"{self.policy.min_support_score:.2f})."
                    ),
                )
            ]
        return []

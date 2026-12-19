"""Grounded generation service (ARCHITECTURE.md §15.1, ADR-0005/0006/0020).

Runs the full generation flow for one question:

    authorized retrieval
    -> evidence formatting with curated/extracted labels
    -> model gateway (approved profile)
    -> strict structured-answer parsing
    -> citation validation with authorization revalidation
    -> terminology consistency
    -> sufficiency gate
    -> GroundedAnswer + GenerationTrace

Authorization and profile errors raise (fail closed). Unparseable model
output, missing evidence and insufficient support produce explicit
abstentions. The trace records the semantic profile, model invocations,
supplied and cited evidence, and every validation decision.
"""

import time
import uuid
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from pydantic import BaseModel, ConfigDict, Field

from rag_foundry.assertions.models import SemanticAssertion
from rag_foundry.generation.answers import GroundedAnswer
from rag_foundry.generation.citations import (
    CitationIssue,
    CitationReport,
    CitationValidator,
)
from rag_foundry.generation.formatting import EvidenceFormatter, EvidencePacket
from rag_foundry.generation.gateway import (
    GenerationRequest,
    ModelGateway,
    ModelInvocationRecord,
)
from rag_foundry.generation.parsing import (
    AnswerParseError,
    StructuredAnswerParser,
)
from rag_foundry.generation.profiles import DataHandlingClass
from rag_foundry.generation.sufficiency import (
    SufficiencyGate,
    SufficiencyResult,
)
from rag_foundry.generation.terminology import (
    TerminologyConsistencyChecker,
    TerminologyFinding,
)
from rag_foundry.retrieval.models import (
    RetrievalFilter,
    RetrievalQuery,
    RetrievalResult,
)
from rag_foundry.retrieval.pipeline import RetrievalPipeline
from rag_foundry.retrieval.security import SecurityContext

SUPPORTED_MODES: Tuple[str, ...] = ("standard",)

PARSE_FAILURE_REASON = (
    "The model output could not be validated against the answer schema."
)
NO_EVIDENCE_REASON = "No authorized evidence was available to answer."


class GenerationTrace(BaseModel):
    """Audit and reproducibility record of one grounded answer."""

    model_config = ConfigDict(frozen=True)

    trace_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    question: str
    mode: str
    user_id: str
    semantic_profile_id: uuid.UUID
    sub_questions: Tuple[str, ...] = ()
    model_invocations: Tuple[ModelInvocationRecord, ...] = ()
    supplied_evidence_ids: Tuple[str, ...] = ()
    supplied_chunk_ids: Tuple[uuid.UUID, ...] = ()
    supplied_assertion_ids: Tuple[uuid.UUID, ...] = ()
    omitted_evidence_count: int = 0
    cited_evidence_ids: Tuple[str, ...] = ()
    invalid_evidence_ids: Tuple[str, ...] = ()
    citation_issues: Tuple[CitationIssue, ...] = ()
    terminology_findings: Tuple[TerminologyFinding, ...] = ()
    sufficiency: Optional[SufficiencyResult] = None
    parse_error: Optional[str] = None
    retrieval_metrics: Dict[str, Any] = Field(default_factory=dict)
    duration_ms: float = Field(default=0.0, ge=0.0)


class GroundedGenerationResult(BaseModel):
    """Answer, the evidence it was built from, and its trace."""

    model_config = ConfigDict(frozen=True)

    answer: GroundedAnswer
    packet: EvidencePacket
    trace: GenerationTrace


class GroundedGenerationService:
    """Produces validated, evidence-linked answers."""

    def __init__(
        self,
        gateway: ModelGateway,
        retrieval_pipeline: RetrievalPipeline,
        citation_validator: CitationValidator,
        profile_id: str,
        profile_version: Optional[int] = None,
        formatter: Optional[EvidenceFormatter] = None,
        parser: Optional[StructuredAnswerParser] = None,
        terminology_checker: Optional[TerminologyConsistencyChecker] = None,
        sufficiency_gate: Optional[SufficiencyGate] = None,
        top_k: int = 8,
    ) -> None:
        """Initialize the service.

        Args:
            gateway: Model gateway (all model calls go through it).
            retrieval_pipeline: Governed retrieval pipeline.
            citation_validator: Post-generation citation validator.
            profile_id: Approved chat-generation profile.
            profile_version: Optional pinned profile version.
            formatter: Evidence formatter.
            parser: Structured answer parser.
            terminology_checker: Optional terminology checker.
            sufficiency_gate: Sufficiency gate.
            top_k: Chunks retrieved per question.
        """
        self.gateway = gateway
        self.retrieval_pipeline = retrieval_pipeline
        self.citation_validator = citation_validator
        self.profile_id = profile_id
        self.profile_version = profile_version
        self.formatter = formatter or EvidenceFormatter()
        self.parser = parser or StructuredAnswerParser()
        self.terminology_checker = terminology_checker
        self.sufficiency_gate = sufficiency_gate or SufficiencyGate()
        self.top_k = top_k

    async def _retrieve(
        self,
        question: str,
        retrieval_filter: RetrievalFilter,
        security_context: SecurityContext,
        min_relevance_score: float,
    ) -> RetrievalResult:
        """Run authorized retrieval on a copy of the caller's filter."""
        query = RetrievalQuery(
            query_text=question,
            filter=retrieval_filter.model_copy(deep=True),
            top_k=self.top_k,
            min_relevance_score=min_relevance_score,
        )
        return await self.retrieval_pipeline.execute(
            query, security_context=security_context
        )

    async def _invoke(
        self,
        messages: List[Any],
        data_classification: DataHandlingClass,
    ) -> Tuple[str, ModelInvocationRecord]:
        """Call the approved profile through the gateway."""
        response = await self.gateway.generate(
            GenerationRequest(
                profile_id=self.profile_id,
                profile_version=self.profile_version,
                messages=messages,
                response_format="json",
                data_classification=data_classification,
            )
        )
        return response.content, response.invocation

    async def answer(
        self,
        question: str,
        retrieval_filter: RetrievalFilter,
        security_context: SecurityContext,
        semantic_profile_id: uuid.UUID,
        mode: str = "standard",
        assertions: Sequence[SemanticAssertion] = (),
        labels: Optional[Mapping[str, str]] = None,
        data_classification: DataHandlingClass = "internal",
        min_relevance_score: float = 0.0,
    ) -> GroundedGenerationResult:
        """Answer a question from authorized evidence.

        Args:
            question: User question.
            retrieval_filter: Workspace and ACL filter (not mutated).
            security_context: Caller identity and grants.
            semantic_profile_id: Active semantic profile.
            mode: QA mode.
            assertions: Candidate assertions; those outside the caller's
                workspaces are dropped before formatting.
            labels: Display labels for assertion entities/properties.
            data_classification: Most sensitive data class in the evidence.
            min_relevance_score: Retrieval abstention threshold.

        Returns:
            The grounded answer, its evidence packet and trace.

        Raises:
            ValueError: Blank question or unsupported mode.
            SecurityAuthorizationError: Caller not authorized.
            ModelProfileError: Profile does not resolve (fail closed).
            ModelGatewayError: Model call failed.
        """
        if not question.strip():
            raise ValueError("question must not be blank")
        if mode not in SUPPORTED_MODES:
            raise ValueError(
                f"Unsupported QA mode {mode!r}; expected one of "
                f"{list(SUPPORTED_MODES)}"
            )
        start = time.perf_counter()
        question = question.strip()

        retrieval = await self._retrieve(
            question, retrieval_filter, security_context, min_relevance_score
        )
        authorized_assertions = [
            a
            for a in assertions
            if security_context.can_access_workspace(a.workspace_id)
        ]
        packet = self.formatter.from_retrieval(
            retrieval,
            semantic_profile_id,
            assertions=authorized_assertions,
            labels=labels,
        )
        return await self._generate(
            question=question,
            mode=mode,
            packet=packet,
            retrieval=retrieval,
            security_context=security_context,
            semantic_profile_id=semantic_profile_id,
            data_classification=data_classification,
            start=start,
        )

    async def _generate(
        self,
        question: str,
        mode: str,
        packet: EvidencePacket,
        retrieval: RetrievalResult,
        security_context: SecurityContext,
        semantic_profile_id: uuid.UUID,
        data_classification: DataHandlingClass,
        start: float,
        sub_questions: Sequence[str] = (),
        prior_invocations: Sequence[ModelInvocationRecord] = (),
        prompt_question: Optional[str] = None,
    ) -> GroundedGenerationResult:
        """Generate, validate and gate an answer over a packet."""
        invocations: List[ModelInvocationRecord] = list(prior_invocations)
        trace_fields: Dict[str, Any] = {
            "question": question,
            "mode": mode,
            "user_id": security_context.user_id,
            "semantic_profile_id": semantic_profile_id,
            "sub_questions": tuple(sub_questions),
            "supplied_evidence_ids": packet.ids,
            "supplied_chunk_ids": tuple(
                r.chunk_id for r in packet.records if r.chunk_id is not None
            ),
            "supplied_assertion_ids": tuple(
                r.assertion_id
                for r in packet.records
                if r.assertion_id is not None
            ),
            "omitted_evidence_count": packet.omitted_count,
            "retrieval_metrics": dict(retrieval.execution_metrics),
        }

        def finish(
            answer: GroundedAnswer, **extra: Any
        ) -> GroundedGenerationResult:
            trace = GenerationTrace(
                **trace_fields,
                **extra,
                model_invocations=tuple(invocations),
                cited_evidence_ids=answer.cited_evidence_ids,
                duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
            )
            return GroundedGenerationResult(
                answer=answer, packet=packet, trace=trace
            )

        if not packet.records:
            reason = (
                retrieval.abstention.reason
                if retrieval.abstention.abstained and retrieval.abstention.reason
                else NO_EVIDENCE_REASON
            )
            return finish(
                GroundedAnswer.abstention(semantic_profile_id, reason)
            )

        messages = self.formatter.build_messages(
            prompt_question or question, packet
        )
        content, invocation = await self._invoke(messages, data_classification)
        invocations.append(invocation)

        try:
            draft = self.parser.parse(content)
        except AnswerParseError as exc:
            return finish(
                GroundedAnswer.abstention(
                    semantic_profile_id, PARSE_FAILURE_REASON, [str(exc)]
                ),
                parse_error=str(exc),
            )

        report: CitationReport = await self.citation_validator.validate(
            draft.claims, packet, security_context
        )
        answer_text, claims = draft.answer, list(report.claims)
        findings: Tuple[TerminologyFinding, ...] = ()
        if self.terminology_checker is not None:
            terminology = self.terminology_checker.check(answer_text, claims)
            answer_text = terminology.answer_text
            claims = list(terminology.claims)
            findings = terminology.findings

        documents_only = all(r.origin == "document" for r in packet.records)
        sufficiency = self.sufficiency_gate.evaluate(
            claims,
            evidence_count=len(packet.records),
            retrieval_abstention=retrieval.abstention if documents_only else None,
            model_sufficient=draft.model_sufficient_evidence,
            invalid_citation_count=len(report.invalid_evidence_ids),
        )
        answer = self.sufficiency_gate.finalize(
            answer_text,
            claims,
            sufficiency,
            semantic_profile_id,
            limitations=draft.limitations,
        )
        return finish(
            answer,
            invalid_evidence_ids=report.invalid_evidence_ids,
            citation_issues=report.issues,
            terminology_findings=findings,
            sufficiency=sufficiency,
        )

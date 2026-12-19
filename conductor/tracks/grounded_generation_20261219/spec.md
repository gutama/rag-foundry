# Specification: Phase 6 — Grounded Generation, Citation Validation & Abstention

## Overview

Phase 5 delivered governed hybrid retrieval that returns authorized, ranked
chunks with `EvidenceItem` citations and a retrieval-level abstention signal.
Phase 6 (ARCHITECTURE.md §15, §16, §21) turns that evidence into **grounded,
structured answers**: every material claim links to supplied evidence, citation
identifiers are validated after generation, governed terminology is enforced,
curated and extracted knowledge are visibly distinguished, and the system
abstains or flags unsupported content instead of inventing support.

Governing ADRs: ADR-0006 (model gateway and approved profiles), ADR-0013
(curated versus extracted knowledge), ADR-0020 (citation validation,
terminology consistency and abstention), ADR-0005 (authorization before
retrieval, revalidated after evidence normalization).

## Requirements

### Functional Requirements

- **FR1 — Model gateway (ADR-0006).** All generation goes through a
  `ModelGateway` that resolves a versioned, approved `ModelProfile` from a
  `ModelProfileRegistry`. Unknown, draft or retired profiles fail closed.
  Domain services never instantiate provider clients directly; providers are
  built by the gateway from registered provider factories.
- **FR2 — Deployment policy.** Profiles declare a deployment class (`local` or
  `remote`). Remote profiles are refused unless the gateway's
  `DeploymentPolicy` explicitly allows remote use; there is no hidden fallback
  from one profile to another.
- **FR3 — Local chat adapters.** A stdlib HTTP chat provider supports Ollama
  `/api/chat` and OpenAI-compatible `/v1/chat/completions` payloads with an
  injectable transport; a deterministic scripted provider supports tests and
  conformance. No new mandatory dependencies.
- **FR4 — Invocation records.** Every gateway call returns a
  `ModelInvocationRecord` (profile id and version, provider, model, revision,
  inference settings, latency, token usage when reported) for traces.
- **FR5 — Structured answer schema.** `AnswerClaim` and `GroundedAnswer`
  follow the §15.2 output contract (claims with evidence ids, concept URIs,
  entity ids; limitations; `sufficient_evidence`; `semantic_profile_id`) and
  add a per-claim knowledge-origin label and validation status.
- **FR6 — Evidence formatter.** Supplied evidence receives stable, opaque
  evidence ids (`E1`…`En`) and an origin label: `document` (retrieved chunk),
  `curated` (approved assertion/registry fact) or `extracted` (candidate
  assertion). Formatter output is deterministic for identical input.
- **FR7 — Structured answer parsing.** Model output is parsed into the answer
  schema strictly (JSON object, optional code fences tolerated); malformed
  output yields a typed parse failure that leads to abstention, never to an
  unvalidated free-text answer.
- **FR8 — Citation validation (ADR-0020).** For each claim, cited evidence ids
  must (a) have been supplied to the model, (b) still be authorized for the
  caller's `SecurityContext` (workspace and security domain), (c) resolve to a
  current, non-superseded document revision and source location, and (d)
  support the claim per a pluggable support scorer. Invalid identifiers are
  rejected and recorded.
- **FR9 — Curated/extracted integrity (ADR-0013).** A claim may not present
  extracted (candidate) knowledge as curated. Answers label every claim's
  origin so consumers can render the distinction.
- **FR10 — Terminology consistency.** Where approved SKOS concepts, ontology
  terms or entity records define preferred labels, the validator detects
  non-preferred aliases and deprecated terms in claims and applies the
  configured policy: `correct`, `flag` or `reject`.
- **FR11 — Sufficiency and abstention.** A `SufficiencyGate` combines
  retrieval abstention, supported-claim ratio, evidence count and citation
  validity into `answer`, `answer_with_warning` or `abstain`, writing
  unsupported portions into `limitations`.
- **FR12 — QA modes.** `GroundedGenerationService` supports `standard`,
  `curated_knowledge` (curated sources only; extracted knowledge excluded) and
  `decomposed` (sub-question decomposition, per-sub-question retrieval,
  grounded synthesis) modes.

### Non-Functional Requirements

- **NFR1:** Air-gapped compatible: stdlib HTTP only, no network access in tests.
- **NFR2:** Deterministic outputs for identical inputs (ordering, ids, traces).
- **NFR3:** >80% coverage for all new modules; full suite stays green.
- **NFR4:** Fail closed on every authorization, profile and parsing error.

## Acceptance Criteria (Phase 6 exit criteria)

- [ ] Every supported claim links to evidence that was supplied to the model.
- [ ] Invalid, unsupplied, unauthorized or superseded citation ids are rejected.
- [ ] Low-evidence questions trigger a warning or explicit abstention.
- [ ] Curated and extracted knowledge are visibly distinguished in answers.
- [ ] An unapproved or unauthorized remote model profile fails closed.
- [ ] Answer traces record model profile, semantic profile and evidence ids.

## Technical Approach

New package `src/rag_foundry/generation/`:

- `profiles.py` — `ModelProfile`, `ModelProfileRegistry`, `DeploymentPolicy`.
- `gateway.py` — `ChatMessage`, `GenerationRequest`, `GenerationResponse`,
  `ChatProvider` protocol, `ModelGateway`, `ModelInvocationRecord`.
- `providers.py` — `ScriptedChatProvider`, `HttpChatProvider`.
- `answers.py` — `AnswerClaim`, `GroundedAnswer`, origin/status enums.
- `formatting.py` — `EvidenceFormatter`, `EvidencePacket`, prompt policy.
- `parsing.py` — `StructuredAnswerParser`.
- `citations.py` — `CitationValidator`, `EvidenceResolver`, `SupportScorer`.
- `terminology.py` — `TerminologyConsistencyChecker`.
- `sufficiency.py` — `SufficiencyGate`, `SufficiencyPolicy`.
- `service.py` — `GroundedGenerationService` and QA modes.

## Out of Scope

- HTTP/REST API endpoints and the chat UI (Phase 7).
- Langfuse/OpenTelemetry export and golden-dataset CI gates (Phase 8).
- LLM-as-judge entailment scoring (pluggable scorer seam only).
- Graph-derived evidence beyond what `RetrievalResult` already carries.

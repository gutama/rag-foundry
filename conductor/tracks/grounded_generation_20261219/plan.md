# Implementation Plan: Phase 6 — Grounded Generation, Citation Validation & Abstention

## Phase 1: Model Gateway & Approved Profiles (ADR-0006) [checkpoint: 11e83ae]

- [x] Task: Build `ModelProfile`, `ModelProfileRegistry` and `DeploymentPolicy` 97474bf
  - [x] Write failing tests in `tests/test_model_profiles.py` covering profile validation (task, provider, model, revision, inference settings, data-handling class, deployment class), approved/draft/retired lifecycle, fail-closed resolution of unknown/unapproved profiles, task mismatch refusal, and remote profiles refused unless the deployment policy allows remote use
  - [x] Implement `src/rag_foundry/generation/__init__.py` and `src/rag_foundry/generation/profiles.py`
  - [x] Refactor and verify >80% coverage
- [x] Task: Implement `ModelGateway`, chat provider protocol and invocation records 4e9171a
  - [x] Write failing tests in `tests/test_model_gateway.py` covering provider construction only via registered factories, fail-closed unapproved profiles, no fallback between profiles, profile inference settings merged under request overrides, `ModelInvocationRecord` contents (profile id/version, provider, model, revision, latency, token usage), and async offload of blocking providers
  - [x] Implement `src/rag_foundry/generation/gateway.py`
  - [x] Refactor and verify >80% coverage
- [x] Task: Implement scripted and stdlib HTTP chat providers 11e83ae
  - [x] Write failing tests in `tests/test_chat_providers.py` covering `ScriptedChatProvider` determinism, `HttpChatProvider` Ollama `/api/chat` and OpenAI-compatible `/v1/chat/completions` payloads and response parsing via an injected transport, JSON-mode request flags, token usage extraction, error handling, and local-versus-remote endpoint classification
  - [x] Implement `src/rag_foundry/generation/providers.py`
  - [x] Refactor and verify >80% coverage
- [x] Task: Phase Verification & Checkpoint (Refer to workflow.md)

## Phase 2: Structured Answer Schema, Evidence Formatting & Parsing [checkpoint: b5111dd]

- [x] Task: Define `AnswerClaim` / `GroundedAnswer` schema with knowledge-origin labels 14a7186
  - [x] Write failing tests in `tests/test_answer_schema.py` for the §15.2 output contract, origin labels (`document`, `curated`, `extracted`), claim validation status, immutability, and JSON round-trip
  - [x] Implement `src/rag_foundry/generation/answers.py`
- [x] Task: Implement `EvidenceFormatter` with stable evidence ids and curated/extracted labelling 6b8f4d7
  - [x] Write failing tests in `tests/test_evidence_formatter.py` covering deterministic `E1..En` ids, document/curated/extracted labelling from `EvidenceItem` and `SemanticAssertion` inputs, exclusion of rejected/superseded/invalid assertions, `curated_only` filtering, character budget truncation, and prompt policy rendering
  - [x] Implement `src/rag_foundry/generation/formatting.py`
- [x] Task: Implement `StructuredAnswerParser` b5111dd
  - [x] Write failing tests in `tests/test_answer_parser.py` covering strict JSON, fenced JSON, missing/extra fields, non-list evidence ids, empty claims, and typed `AnswerParseError` on malformed output
  - [x] Implement `src/rag_foundry/generation/parsing.py`
- [x] Task: Phase Verification & Checkpoint (Refer to workflow.md)

## Phase 3: Citation Validation, Terminology Consistency & Sufficiency (ADR-0020) [checkpoint: eccaa5e]

- [x] Task: Implement `CitationValidator` with authorization revalidation and revision checks 2422352
  - [x] Write failing tests in `tests/test_citation_validator.py` covering unsupplied ids, unauthorized workspace/domain evidence, superseded document revisions, unresolvable source locations, lexical support scoring, curated-claim-citing-extracted-evidence rejection, and an in-memory plus DB-backed `EvidenceResolver`
  - [x] Implement `src/rag_foundry/generation/citations.py`
- [x] Task: Implement `TerminologyConsistencyChecker` 2e49d08
  - [x] Write failing tests in `tests/test_terminology_consistency.py` covering SKOS alt-label to pref-label correction, deprecated concept detection, entity alias normalisation, word-boundary matching, and `correct`/`flag`/`reject` policies
  - [x] Implement `src/rag_foundry/generation/terminology.py`
- [x] Task: Implement `SufficiencyGate` and abstention rules eccaa5e
  - [x] Write failing tests in `tests/test_sufficiency_gate.py` covering retrieval abstention pass-through, supported-claim ratio and evidence count thresholds, `answer`/`answer_with_warning`/`abstain` outcomes, and limitations text for unsupported portions
  - [x] Implement `src/rag_foundry/generation/sufficiency.py`
- [x] Task: Phase Verification & Checkpoint (Refer to workflow.md)

## Phase 4: Grounded Generation Service, QA Modes & Exit-Criteria Suite

- [x] Task: Implement `GroundedGenerationService` (standard mode) with full answer trace cbbef8a
  - [x] Write failing tests in `tests/test_grounded_generation_service.py` covering retrieval → formatting → gateway → parsing → validation → terminology → sufficiency, trace contents (model invocation, semantic profile, evidence ids, validation decisions), and fail-closed parse/profile errors
  - [x] Implement `src/rag_foundry/generation/service.py`
- [x] Task: Add `curated_knowledge` and `decomposed` QA modes f428371
  - [x] Write failing tests covering curated-only evidence selection, decomposition into bounded sub-questions with per-sub-question authorized retrieval, and grounded synthesis with merged evidence ids
  - [x] Implement modes in `src/rag_foundry/generation/service.py`
- [ ] Task: End-to-end Phase 6 exit-criteria suite
  - [ ] Write `tests/test_phase6_end_to_end.py` exercising ingestion → indexing → retrieval → grounded generation and asserting all six acceptance criteria in `spec.md`
  - [ ] Verify the full `pytest` suite and coverage gates pass
- [ ] Task: Phase Verification & Checkpoint (Refer to workflow.md)

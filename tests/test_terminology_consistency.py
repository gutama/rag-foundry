"""Tests for governed terminology consistency checks (ADR-0020)."""

import uuid
from typing import Any, Dict

import pytest

from rag_foundry.entities.models import Entity
from rag_foundry.generation.answers import AnswerClaim
from rag_foundry.generation.terminology import (
    TermEntry,
    TerminologyConsistencyChecker,
    TerminologyPolicy,
    TerminologyVocabulary,
)
from rag_foundry.taxonomy.models import SKOSConceptModel

WS = uuid.UUID("00000000-0000-0000-0000-000000000001")
PROFILE = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
SCHEME = "https://ex.org/scheme/records"
RETENTION = "https://ex.org/c/retention-period"
LEGACY = "https://ex.org/c/archival-hold"
TREASURY_ID = uuid.UUID("00000000-0000-0000-0000-00000000e001")
OLD_TREASURY_ID = uuid.UUID("00000000-0000-0000-0000-00000000e002")
RETIRED_ID = uuid.UUID("00000000-0000-0000-0000-00000000e003")


def _concept(**overrides: Any) -> SKOSConceptModel:
    fields: Dict[str, Any] = {
        "scheme_uri": SCHEME,
        "uri": RETENTION,
        "pref_label": "retention period",
        "alt_labels": ["retention term", "keep period"],
        "hidden_labels": ["retension period"],
    }
    fields.update(overrides)
    return SKOSConceptModel(**fields)


def _entity(**overrides: Any) -> Entity:
    fields: Dict[str, Any] = {
        "id": TREASURY_ID,
        "workspace_id": WS,
        "semantic_profile_id": PROFILE,
        "canonical_uri": "https://ex.org/e/treasury",
        "ontology_class_uri": "https://ex.org/onto#Department",
        "preferred_labels": {"en": "Treasury Department", "id": "Departemen Keuangan"},
        "aliases": {"en": ["the Treasury", "Finance Office"]},
    }
    fields.update(overrides)
    return Entity(**fields)


def _vocabulary() -> TerminologyVocabulary:
    return TerminologyVocabulary.from_sources(
        concepts=[
            _concept(),
            _concept(
                uri=LEGACY,
                pref_label="archival hold",
                alt_labels=["legacy hold"],
                hidden_labels=[],
                is_deprecated=True,
                deprecation_note="Use litigation hold.",
            ),
        ],
        entities=[
            _entity(),
            _entity(
                id=OLD_TREASURY_ID,
                canonical_uri="https://ex.org/e/old-treasury",
                preferred_labels={"en": "Office of Finance"},
                aliases={},
                status="merged",
                merged_into_id=TREASURY_ID,
            ),
            _entity(
                id=RETIRED_ID,
                canonical_uri="https://ex.org/e/records-bureau",
                preferred_labels={"en": "Records Bureau"},
                aliases={},
                status="deprecated",
            ),
        ],
    )


def _claim(text: str, **overrides: Any) -> AnswerClaim:
    fields: Dict[str, Any] = {
        "text": text,
        "evidence_ids": ("E1",),
        "status": "supported",
    }
    fields.update(overrides)
    return AnswerClaim(**fields)


class TestVocabulary:
    """Vocabulary construction from governed sources."""

    def test_entries_from_sources(self) -> None:
        vocab = _vocabulary()
        by_surface = {e.surface.lower(): e for e in vocab.entries}
        assert by_surface["retention term"].preferred_label == "retention period"
        assert by_surface["retention term"].kind == "alt_label"
        assert by_surface["retension period"].kind == "hidden_label"
        assert by_surface["archival hold"].kind == "deprecated_concept"
        assert by_surface["archival hold"].preferred_label is None
        assert by_surface["archival hold"].note == "Use litigation hold."
        assert by_surface["legacy hold"].kind == "deprecated_concept"
        assert by_surface["the treasury"].preferred_label == "Treasury Department"
        assert by_surface["the treasury"].entity_id == TREASURY_ID
        assert by_surface["finance office"].kind == "entity_alias"
        assert by_surface["office of finance"].kind == "merged_entity"
        assert by_surface["office of finance"].preferred_label == (
            "Treasury Department"
        )
        assert by_surface["office of finance"].entity_id == TREASURY_ID
        assert by_surface["records bureau"].kind == "deprecated_entity"
        # Preferred labels in other languages are never "corrected".
        assert "departemen keuangan" not in by_surface
        assert "treasury department" not in by_surface

    def test_language_selection(self) -> None:
        vocab = TerminologyVocabulary.from_sources(
            entities=[_entity()], language="id"
        )
        alias = {e.surface: e for e in vocab.entries}["the Treasury"]
        assert alias.preferred_label == "Departemen Keuangan"

    def test_preferred_label_of_another_term_is_not_flagged(self) -> None:
        vocab = TerminologyVocabulary.from_sources(
            concepts=[
                _concept(alt_labels=["records schedule"]),
                _concept(
                    uri="https://ex.org/c/schedule",
                    pref_label="records schedule",
                    alt_labels=[],
                    hidden_labels=[],
                ),
            ]
        )
        assert "records schedule" not in {e.surface for e in vocab.entries}

    def test_merged_entity_with_unknown_survivor_is_deprecated(self) -> None:
        orphan = _entity(
            id=OLD_TREASURY_ID,
            canonical_uri="https://ex.org/e/old",
            preferred_labels={"en": "Office of Finance"},
            aliases={},
            status="merged",
            merged_into_id=uuid.uuid4(),
        )
        vocab = TerminologyVocabulary.from_sources(entities=[orphan])
        assert vocab.entries[0].kind == "deprecated_entity"


class TestChecker:
    """Detection and policies."""

    def test_correct_policy_rewrites_claims_and_answer(self) -> None:
        checker = TerminologyConsistencyChecker(_vocabulary())
        report = checker.check(
            "The Retention Term is set by the Treasury.",
            [_claim("The retention term is seven years.")],
        )
        assert report.answer_text == (
            "The retention period is set by Treasury Department."
        )
        claim = report.claims[0]
        assert claim.text == "The retention period is seven years."
        assert claim.status == "supported"
        assert RETENTION in claim.concept_uris
        assert any("retention period" in n for n in claim.validation_notes)
        assert report.corrected_count == 3
        assert report.has_rejections is False

    def test_entity_correction_adds_entity_id(self) -> None:
        checker = TerminologyConsistencyChecker(_vocabulary())
        report = checker.check("", [_claim("The Office of Finance approved it.")])
        claim = report.claims[0]
        assert claim.text == "The Treasury Department approved it."
        assert TREASURY_ID in claim.entity_ids

    def test_word_boundaries_respected(self) -> None:
        checker = TerminologyConsistencyChecker(_vocabulary())
        report = checker.check(
            "Unretention terms and retention terminology.",
            [_claim("Keep periodical reviews.")],
        )
        assert report.findings == ()
        assert report.answer_text == "Unretention terms and retention terminology."

    def test_longest_match_wins(self) -> None:
        vocab = TerminologyVocabulary(
            [
                TermEntry(surface="hold", preferred_label="pause",
                          source_uri="u:1", kind="alt_label"),
                TermEntry(surface="legal hold", preferred_label="litigation hold",
                          source_uri="u:2", kind="alt_label"),
            ]
        )
        report = TerminologyConsistencyChecker(vocab).check(
            "A legal hold applies.", []
        )
        assert report.answer_text == "A litigation hold applies."
        assert [f.surface for f in report.findings] == ["legal hold"]

    def test_flag_policy_keeps_text(self) -> None:
        checker = TerminologyConsistencyChecker(
            _vocabulary(), TerminologyPolicy(non_preferred_action="flag")
        )
        report = checker.check("", [_claim("The retention term is seven years.")])
        claim = report.claims[0]
        assert claim.text == "The retention term is seven years."
        assert claim.status == "supported"
        assert claim.validation_notes
        assert report.findings[0].action == "flag"
        assert report.corrected_count == 0

    def test_reject_policy_rejects_claim(self) -> None:
        checker = TerminologyConsistencyChecker(
            _vocabulary(), TerminologyPolicy(non_preferred_action="reject")
        )
        report = checker.check(
            "The retention term is short.",
            [_claim("The retention term is seven years.")],
        )
        assert report.claims[0].status == "rejected"
        assert report.has_rejections is True
        answer_finding = [f for f in report.findings if f.claim_index is None][0]
        assert answer_finding.action == "flag"
        assert report.answer_text == "The retention term is short."

    @pytest.mark.parametrize(
        "action,status", [("flag", "supported"), ("reject", "rejected")]
    )
    def test_deprecated_terms(self, action: str, status: str) -> None:
        checker = TerminologyConsistencyChecker(
            _vocabulary(), TerminologyPolicy(deprecated_action=action)
        )
        report = checker.check(
            "", [_claim("An archival hold applies to the Records Bureau.")]
        )
        claim = report.claims[0]
        assert claim.text == "An archival hold applies to the Records Bureau."
        assert claim.status == status
        kinds = sorted(f.kind for f in report.findings)
        assert kinds == ["deprecated_concept", "deprecated_entity"]
        assert any("Use litigation hold." in n for n in claim.validation_notes)

    def test_deprecated_policy_cannot_correct(self) -> None:
        with pytest.raises(ValueError):
            TerminologyPolicy(deprecated_action="correct")

    def test_empty_vocabulary_is_noop(self) -> None:
        checker = TerminologyConsistencyChecker(TerminologyVocabulary())
        claims = [_claim("The retention term is seven years.")]
        report = checker.check("Answer.", claims)
        assert report.claims == tuple(claims)
        assert report.answer_text == "Answer."
        assert report.findings == ()

    def test_finding_positions_are_claim_indexed(self) -> None:
        checker = TerminologyConsistencyChecker(_vocabulary())
        report = checker.check(
            "", [_claim("Nothing here."), _claim("Ask the Treasury.")]
        )
        assert [(f.claim_index, f.surface) for f in report.findings] == [
            (2, "the Treasury")
        ]

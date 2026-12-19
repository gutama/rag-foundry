"""Governed terminology consistency checks for answers (ADR-0020).

Where approved SKOS concepts or entity records define preferred labels, the
checker finds non-preferred surface forms (alternative and hidden labels,
entity aliases, labels of merged entities) and deprecated terms in answer
text and claims, then applies the configured policy:

- ``correct``: replace the term with its preferred label;
- ``flag``: keep the text and record a validation note;
- ``reject``: mark the claim rejected.

Deprecated terms have no safe automatic replacement, so they can only be
flagged or rejected. Matching is case-insensitive on word boundaries and the
longest matching term wins.
"""

import re
import uuid
from typing import Dict, Iterable, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field

from rag_foundry.entities.models import Entity
from rag_foundry.generation.answers import AnswerClaim
from rag_foundry.taxonomy.models import SKOSConceptModel

TermKind = Literal[
    "alt_label",
    "hidden_label",
    "entity_alias",
    "merged_entity",
    "deprecated_concept",
    "deprecated_entity",
]
TermAction = Literal["correct", "flag", "reject"]

_DEPRECATED_KINDS = frozenset({"deprecated_concept", "deprecated_entity"})
_CONCEPT_KINDS = frozenset({"alt_label", "hidden_label"})


class TermEntry(BaseModel):
    """A governed non-preferred or deprecated surface form."""

    model_config = ConfigDict(frozen=True)

    surface: str = Field(min_length=1, description="Term as it may appear")
    preferred_label: Optional[str] = Field(
        default=None, description="Replacement; None if none is approved"
    )
    source_uri: str = Field(description="Concept or entity IRI")
    kind: TermKind
    entity_id: Optional[uuid.UUID] = Field(
        default=None, description="Entity the preferred label names"
    )
    note: Optional[str] = Field(default=None, description="Steward note")

    @property
    def is_deprecated(self) -> bool:
        """Whether the term is deprecated rather than merely non-preferred."""
        return self.kind in _DEPRECATED_KINDS


def _preferred(entity: Entity, language: str) -> str:
    """Return an entity's preferred label in a language, else a fallback."""
    if language in entity.preferred_labels:
        return entity.preferred_labels[language]
    return entity.preferred_labels[sorted(entity.preferred_labels)[0]]


class TerminologyVocabulary:
    """Set of governed terms the checker looks for."""

    def __init__(self, entries: Iterable[TermEntry] = ()) -> None:
        """Initialize the vocabulary.

        Args:
            entries: Term entries; later duplicates of a surface are ignored.
        """
        unique: Dict[str, TermEntry] = {}
        for entry in entries:
            unique.setdefault(entry.surface.casefold(), entry)
        self.entries: Tuple[TermEntry, ...] = tuple(
            sorted(
                unique.values(),
                key=lambda e: (-len(e.surface), e.surface.casefold()),
            )
        )
        self._by_surface = {e.surface.casefold(): e for e in self.entries}
        self._pattern: Optional[re.Pattern[str]] = None
        if self.entries:
            alternation = "|".join(re.escape(e.surface) for e in self.entries)
            self._pattern = re.compile(
                rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE
            )

    def lookup(self, matched_text: str) -> TermEntry:
        """Return the entry for a matched surface form."""
        return self._by_surface[matched_text.casefold()]

    @property
    def pattern(self) -> Optional["re.Pattern[str]"]:
        """Compiled matcher, or None for an empty vocabulary."""
        return self._pattern

    @classmethod
    def from_sources(
        cls,
        concepts: Iterable[SKOSConceptModel] = (),
        entities: Iterable[Entity] = (),
        language: str = "en",
    ) -> "TerminologyVocabulary":
        """Build a vocabulary from SKOS concepts and entity records.

        Preferred labels of active concepts and entities (in any language)
        are protected: they are never reported, even if another term lists
        them as an alternative label.

        Args:
            concepts: Concepts of the active, approved scheme.
            entities: Entities of the active semantic profile.
            language: Language of the preferred labels used as replacements.

        Returns:
            The vocabulary.
        """
        concept_list = list(concepts)
        entity_list = list(entities)
        by_id = {e.id: e for e in entity_list}
        protected = {
            c.pref_label.casefold() for c in concept_list if not c.is_deprecated
        }
        for entity in entity_list:
            if entity.status == "active":
                protected.update(
                    label.casefold() for label in entity.preferred_labels.values()
                )

        entries: List[TermEntry] = []
        for concept in concept_list:
            if concept.is_deprecated:
                for label in [concept.pref_label, *concept.alt_labels]:
                    entries.append(
                        TermEntry(
                            surface=label,
                            source_uri=concept.uri,
                            kind="deprecated_concept",
                            note=concept.deprecation_note,
                        )
                    )
                continue
            for kind, labels in (
                ("alt_label", concept.alt_labels),
                ("hidden_label", concept.hidden_labels),
            ):
                for label in labels:
                    entries.append(
                        TermEntry(
                            surface=label,
                            preferred_label=concept.pref_label,
                            source_uri=concept.uri,
                            kind=kind,
                        )
                    )

        for entity in entity_list:
            if entity.status == "active":
                preferred = _preferred(entity, language)
                for label in entity.all_labels():
                    entries.append(
                        TermEntry(
                            surface=label,
                            preferred_label=preferred,
                            source_uri=entity.canonical_uri,
                            kind="entity_alias",
                            entity_id=entity.id,
                        )
                    )
                continue
            survivor = (
                by_id.get(entity.merged_into_id)
                if entity.merged_into_id is not None
                else None
            )
            for label in entity.all_labels():
                if survivor is not None and survivor.status == "active":
                    entries.append(
                        TermEntry(
                            surface=label,
                            preferred_label=_preferred(survivor, language),
                            source_uri=entity.canonical_uri,
                            kind="merged_entity",
                            entity_id=survivor.id,
                        )
                    )
                else:
                    entries.append(
                        TermEntry(
                            surface=label,
                            source_uri=entity.canonical_uri,
                            kind="deprecated_entity",
                        )
                    )

        return cls(e for e in entries if e.surface.casefold() not in protected)


class TerminologyPolicy(BaseModel):
    """What to do with non-preferred and deprecated terms."""

    model_config = ConfigDict(frozen=True)

    non_preferred_action: TermAction = Field(default="correct")
    deprecated_action: Literal["flag", "reject"] = Field(default="flag")


class TerminologyFinding(BaseModel):
    """One governed term found in the answer."""

    model_config = ConfigDict(frozen=True)

    claim_index: Optional[int] = Field(
        default=None, description="1-based claim; None for the answer text"
    )
    surface: str
    preferred_label: Optional[str] = None
    source_uri: str
    kind: TermKind
    action: TermAction
    message: str


class TerminologyReport(BaseModel):
    """Answer text and claims after terminology checks."""

    model_config = ConfigDict(frozen=True)

    answer_text: str
    claims: Tuple[AnswerClaim, ...] = Field(default=())
    findings: Tuple[TerminologyFinding, ...] = Field(default=())

    @property
    def corrected_count(self) -> int:
        """Number of replacements made."""
        return sum(1 for f in self.findings if f.action == "correct")

    @property
    def has_rejections(self) -> bool:
        """Whether any claim was rejected for terminology."""
        return any(
            f.action == "reject" and f.claim_index is not None
            for f in self.findings
        )


class TerminologyConsistencyChecker:
    """Applies terminology policy to answer text and claims."""

    def __init__(
        self,
        vocabulary: TerminologyVocabulary,
        policy: Optional[TerminologyPolicy] = None,
    ) -> None:
        """Initialize the checker.

        Args:
            vocabulary: Governed terms.
            policy: Actions per term class; correct/flag if omitted.
        """
        self.vocabulary = vocabulary
        self.policy = policy or TerminologyPolicy()

    def _action(self, entry: TermEntry, in_claim: bool) -> TermAction:
        """Return the action for a term in a claim or the answer text."""
        if entry.is_deprecated or entry.preferred_label is None:
            action: TermAction = self.policy.deprecated_action
        else:
            action = self.policy.non_preferred_action
        if action == "reject" and not in_claim:
            return "flag"
        return action

    def _message(self, entry: TermEntry, action: TermAction) -> str:
        """Describe a finding for notes and traces."""
        if entry.is_deprecated or entry.preferred_label is None:
            text = f"'{entry.surface}' is a deprecated term ({entry.source_uri})."
            if entry.note:
                text += f" {entry.note}"
            return text
        verb = {
            "correct": "Replaced",
            "flag": "Non-preferred term",
            "reject": "Rejected non-preferred term",
        }[action]
        return (
            f"{verb} '{entry.surface}'; preferred term is "
            f"'{entry.preferred_label}'."
        )

    def _apply(
        self, text: str, claim_index: Optional[int]
    ) -> Tuple[str, List[Tuple[TermEntry, TerminologyFinding]]]:
        """Scan one text, applying corrections; return text and findings."""
        pattern = self.vocabulary.pattern
        if pattern is None:
            return text, []
        found: List[Tuple[TermEntry, TerminologyFinding]] = []

        def replace(match: "re.Match[str]") -> str:
            entry = self.vocabulary.lookup(match.group(0))
            action = self._action(entry, in_claim=claim_index is not None)
            found.append(
                (
                    entry,
                    TerminologyFinding(
                        claim_index=claim_index,
                        surface=entry.surface,
                        preferred_label=entry.preferred_label,
                        source_uri=entry.source_uri,
                        kind=entry.kind,
                        action=action,
                        message=self._message(entry, action),
                    ),
                )
            )
            if action == "correct" and entry.preferred_label is not None:
                return entry.preferred_label
            return match.group(0)

        return pattern.sub(replace, text), found

    def check(
        self, answer_text: str, claims: Sequence[AnswerClaim]
    ) -> TerminologyReport:
        """Check and apply policy to answer text and claims.

        Args:
            answer_text: Final answer text.
            claims: Claims after citation validation.

        Returns:
            Report with updated text, claims and findings.
        """
        new_answer, answer_found = self._apply(answer_text, None)
        findings = [finding for _, finding in answer_found]
        new_claims: List[AnswerClaim] = []
        for index, claim in enumerate(claims, start=1):
            text, found = self._apply(claim.text, index)
            if not found:
                new_claims.append(claim)
                continue
            concept_uris = list(claim.concept_uris)
            entity_ids = list(claim.entity_ids)
            status = claim.status
            for entry, finding in found:
                if finding.action == "correct":
                    if entry.kind in _CONCEPT_KINDS:
                        concept_uris.append(entry.source_uri)
                    if entry.entity_id is not None:
                        entity_ids.append(entry.entity_id)
                elif finding.action == "reject":
                    status = "rejected"
            new_claims.append(
                claim.model_copy(
                    update={
                        "text": text,
                        "status": status,
                        "concept_uris": tuple(dict.fromkeys(concept_uris)),
                        "entity_ids": tuple(dict.fromkeys(entity_ids)),
                        "validation_notes": claim.validation_notes
                        + tuple(f.message for _, f in found),
                    }
                )
            )
            findings.extend(f for _, f in found)
        return TerminologyReport(
            answer_text=new_answer,
            claims=tuple(new_claims),
            findings=tuple(findings),
        )

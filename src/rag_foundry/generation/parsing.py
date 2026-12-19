"""Strict parsing of model output into a ``DraftAnswer`` (ADR-0020).

The model is asked for one JSON object. Surrounding Markdown code fences are
tolerated; anything else that is not a JSON object matching the answer
schema raises ``AnswerParseError``. The caller then abstains: unparsed free
text is never shown as an answer, because its claims cannot be validated.
"""

import json
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from rag_foundry.generation.answers import AnswerClaim, DraftAnswer

_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(?P<body>.*)\n```$", re.DOTALL)
_ORIGINS = ("document", "curated", "extracted")
_RAW_LIMIT = 500


class AnswerParseError(ValueError):
    """Raised when model output does not match the answer schema."""

    def __init__(self, message: str, raw_output: str) -> None:
        """Initialize the error.

        Args:
            message: What was wrong.
            raw_output: The offending output (kept truncated for traces).
        """
        super().__init__(message)
        self.raw_output = raw_output[:_RAW_LIMIT]


def _normalize_evidence_id(value: str) -> str:
    """Strip whitespace and brackets; upper-case E-style ids."""
    cleaned = value.strip().strip("[]").strip()
    if re.fullmatch(r"[eE]\d+", cleaned):
        return cleaned.upper()
    return cleaned


class StructuredAnswerParser:
    """Parses model output into a ``DraftAnswer``."""

    def parse(self, raw_output: str) -> DraftAnswer:
        """Parse model output strictly.

        Args:
            raw_output: Text returned by the model.

        Returns:
            The parsed, unvalidated draft answer.

        Raises:
            AnswerParseError: If the output is not a valid answer object.
        """
        payload = self._load_object(raw_output)

        def fail(message: str) -> AnswerParseError:
            return AnswerParseError(message, raw_output)

        answer = payload.get("answer")
        if not isinstance(answer, str):
            raise fail("Field 'answer' must be a string.")

        claims_raw = payload.get("claims")
        if not isinstance(claims_raw, list):
            raise fail("Field 'claims' must be a list.")
        claims = [
            self._parse_claim(index, item, raw_output)
            for index, item in enumerate(claims_raw, start=1)
        ]

        limitations = payload.get("limitations", [])
        if not isinstance(limitations, list) or not all(
            isinstance(item, str) for item in limitations
        ):
            raise fail("Field 'limitations' must be a list of strings.")

        sufficient = payload.get("sufficient_evidence")
        if sufficient is not None and not isinstance(sufficient, bool):
            raise fail("Field 'sufficient_evidence' must be a boolean.")

        return DraftAnswer(
            answer=answer.strip(),
            claims=tuple(claims),
            limitations=tuple(i.strip() for i in limitations if i.strip()),
            model_sufficient_evidence=sufficient,
        )

    def _load_object(self, raw_output: str) -> Dict[str, Any]:
        """Decode the output as a JSON object, unwrapping code fences."""
        text = raw_output.strip()
        match = _FENCE.match(text)
        if match:
            text = match.group("body").strip()
        if not text:
            raise AnswerParseError("Model output is empty.", raw_output)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AnswerParseError(
                f"Model output is not valid JSON: {exc.msg}", raw_output
            ) from exc
        if not isinstance(payload, dict):
            raise AnswerParseError(
                "Model output must be a JSON object.", raw_output
            )
        return payload

    def _string_list(
        self, item: Dict[str, Any], key: str, required: bool
    ) -> Optional[List[str]]:
        """Return a list-of-strings field, or None if it is invalid."""
        if key not in item:
            return None if required else []
        value = item[key]
        if not isinstance(value, list) or not all(
            isinstance(v, str) for v in value
        ):
            return None
        return value

    def _parse_claim(
        self, index: int, item: Any, raw_output: str
    ) -> AnswerClaim:
        """Parse one claim object."""
        prefix = f"claim {index}"

        def fail(message: str) -> AnswerParseError:
            return AnswerParseError(f"{prefix}: {message}", raw_output)

        if not isinstance(item, dict):
            raise fail("must be an object.")
        text = item.get("text")
        if not isinstance(text, str):
            raise fail("field 'text' must be a string.")

        evidence_ids = self._string_list(item, "evidence_ids", required=True)
        if evidence_ids is None:
            raise fail("field 'evidence_ids' must be a list of strings.")
        concept_uris = self._string_list(item, "concept_uris", required=False)
        if concept_uris is None:
            raise fail("field 'concept_uris' must be a list of strings.")
        entity_raw = self._string_list(item, "entity_ids", required=False)
        if entity_raw is None:
            raise fail("field 'entity_ids' must be a list of UUID strings.")
        try:
            entity_ids: Tuple[uuid.UUID, ...] = tuple(
                uuid.UUID(value) for value in entity_raw
            )
        except ValueError as exc:
            raise fail("field 'entity_ids' must contain UUIDs.") from exc

        origin = item.get("origin", "document")
        if origin not in _ORIGINS:
            raise fail(f"field 'origin' must be one of {list(_ORIGINS)}.")

        try:
            return AnswerClaim(
                text=text,
                evidence_ids=tuple(
                    _normalize_evidence_id(v) for v in evidence_ids if v.strip()
                ),
                concept_uris=tuple(concept_uris),
                entity_ids=entity_ids,
                origin=origin,
            )
        except ValidationError as exc:
            raise fail(f"invalid claim ({exc.error_count()} error(s)).") from exc

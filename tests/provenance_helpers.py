"""Chunk provenance resolvers for GroundedQAPipeline tests without a database."""

import uuid
from typing import AbstractSet, Any, Collection, Dict, Mapping, Sequence

from rag_foundry.retrieval.lexical import LexicalRetriever


def lexical_provenance(
    lex: LexicalRetriever,
    superseded: Collection[uuid.UUID] = (),
) -> Dict[str, Any]:
    """Resolvers reading a LexicalRetriever's live records.

    Returns keyword arguments for GroundedQAPipeline: chunk domains come from
    each record's ``security_domain`` (removed records resolve to nothing) and
    every document version not listed in ``superseded`` is current.
    """

    async def domains(
        workspace_id: uuid.UUID, chunk_ids: Sequence[uuid.UUID]
    ) -> Mapping[uuid.UUID, str]:
        records = lex._records
        return {
            cid: records[cid].security_domain
            for cid in chunk_ids
            if cid in records and records[cid].workspace_id == workspace_id
        }

    async def current(
        workspace_id: uuid.UUID, version_ids: Sequence[uuid.UUID]
    ) -> AbstractSet[uuid.UUID]:
        del workspace_id
        return {v for v in version_ids if v not in set(superseded)}

    return {
        "chunk_domain_resolver": domains,
        "current_version_resolver": current,
    }

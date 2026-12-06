"""What Memory derivation reports to the core's plans: reprocess estimates and staged derivations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from apive.models import ContentItem
from apive.pipeline.derivation import UnitEstimate
from apive.pipeline.memory_extractor import ExtractionReading
from apive.pipeline.projection_context import (
    ProjectionEvidencePlanningFailure,
    whole_revision_extraction_authority,
)
from apive.pipeline.revision_assessment import RevisionAssessmentContext
from apive.pipeline.stored_document import (
    StoredDocumentUnavailable,
    StoredDocumentUnavailableReason,
    document_content_item,
)
from apive.storage.memory_records.source_derivation import STAGED_DERIVATION_STATUSES
from apive.source_projection import SourceProjection

__all__ = ["MemoryDerivationInspector"]

# Model requests a reprocessed Unit needs besides extraction and Support
# reading, when nothing has to be split: one Candidate admission request, and
# one Relation request when the Unit has active Supports.
_ADMISSION_REQUESTS_PER_UNIT = 1
_RELATION_REQUESTS_PER_SUPPORTED_UNIT = 1


class MemoryDerivationInspector:
    """Reads Memory derivation state for the reprocess preview and device acquisition.

    A reprocess estimate counts one extraction item per ReadingGroup that
    holds authorized Primary content; the runner packs items into fewer
    requests. To them come one Candidate admission request, one Relation request when the Unit has Supports, and
    one whole-Unit reading per Support (Supports can share a request). It
    leaves out requests split for capacity, Support readings that take several
    steps, extraction corrections, entity resolution and memory relation
    classification.
    """

    async def estimate(self, db: Any, committed: SourceProjection, *, document_id: str) -> UnitEstimate:
        authority = whole_revision_extraction_authority(committed)
        if isinstance(authority, ProjectionEvidencePlanningFailure):
            raise StoredDocumentUnavailable(StoredDocumentUnavailableReason.EXTRACTION_UNPLANNABLE, document_id)
        unit_revision = committed.source_unit_revisions[0]
        context = RevisionAssessmentContext(projection=committed, base=None, access_context_hash=committed.source_id)
        extraction = ExtractionReading.of_authority(
            context, authority, source_type=committed.source_type, doc_type=committed.source_type,
        )
        support_units = await db.get_source_unit_support_unit_ids(unit_revision.source_unit_id)
        active_ids = {memory.id for memory in await db.list_active_memories(tuple(sorted(support_units)))}
        support_readings = sum(len(support_units[memory_id]) for memory_id in active_ids)
        relation_requests = _RELATION_REQUESTS_PER_SUPPORTED_UNIT if support_readings else 0
        return UnitEstimate(
            kept_count=len(active_ids),
            reading_count=support_readings,
            reading_group_count=len(context.reading_groups(context.full_fragments)),
            extraction_item_count=len(extraction.items),
            reading_chars=sum(len(fragment.presentation_text) for fragment in context.full_fragments),
            estimated_model_calls=(
                len(extraction.items) + _ADMISSION_REQUESTS_PER_UNIT + relation_requests + support_readings
            ),
        )

    async def staged_documents(self, db: Any, source_id: str) -> Mapping[str, ContentItem]:
        return {
            attempt.context.document.doc_id: document_content_item(attempt.context.document)
            for attempt in await db.list_source_derivation_attempts(
                source_id=source_id, statuses=STAGED_DERIVATION_STATUSES
            )
        }

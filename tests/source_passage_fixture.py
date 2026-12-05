"""A stored Notion page and the passage rows it compiles to, for the Source Passage tests."""

from __future__ import annotations

from memforge.source_adapters.contracts import MARKDOWN_STRUCTURAL_PROFILE
from memforge.source_projection import (
    ProjectionCoverage,
    SourceObservation,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitRevision,
    UnitTitle,
)
from memforge.storage.database import Database

GUIDE = "# Payroll\n\nPayroll runs monthly.\n\n## Approvals\n\nA7 needs two approvers.\n"


class NoVectors:
    async def reindex_memory_access(self, memory_id: str) -> None:
        raise AssertionError("no Memory is involved")


def page_projection(
    run_id: str, revision_id: str | None, content: str = GUIDE, *, title: str = "Payroll guide",
    unit: str = "unit-1", source_id: str = "src-1", observed_at: str = "2026-07-01T00:00:00Z",
) -> SourceProjection:
    """One Notion page whose body is ``content``; with no revision the page holds no body."""

    observation = SourceObservation(
        id=f"obs-{unit}", source_id=source_id, source_unit_id=unit, observation_type="page_body",
        provider_key=f"{unit}:body", locator={},
    )
    revisions = () if revision_id is None else (SourceObservationRevision(
        id=revision_id, observation_id=observation.id, semantic_hash=revision_id, content=content,
        observed_at=observed_at, evidence_profile=MARKDOWN_STRUCTURAL_PROFILE,
    ),)
    return SourceProjection(
        run_id=run_id, source_id=source_id, source_type="notion", scope={},
        coverage=ProjectionCoverage.COMPLETE_SNAPSHOT,
        observations=(observation,) if revisions else (),
        observation_revisions=revisions,
        source_units=(SourceUnit(id=unit, source_id=source_id, unit_type="notion_page", provider_key=unit),),
        source_unit_revisions=(SourceUnitRevision(
            id=f"unitrev-{run_id}", source_unit_id=unit, semantic_hash=f"unit-{revision_id}",
            observation_revision_ids=tuple(revision.id for revision in revisions),
        ),),
        relations=(), deltas=(), checkpoint={},
        unit_title=UnitTitle("Notion page", (("Title", title),)),
    )


async def table_rows(db: Database, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    async with db.db.execute(sql, params) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def outbox_statuses(db: Database) -> dict[str, str]:
    return dict(await table_rows(db, "SELECT passage_id, status FROM passage_vector_outbox"))

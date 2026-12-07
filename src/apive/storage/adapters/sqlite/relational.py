"""SqliteRelationalStore: the core's source-of-truth rows.

Row writes stay inside the Database methods, so this store delegates rather
than relocating SQL. A module that keeps rows of its own extends it.
"""

from __future__ import annotations

import logging
from typing import Any, Collection, Mapping, Sequence


from apive.sources.item_failures import SourceItemFailure
from apive.models import (
    DocumentRecord,
    Project,
    SourceUnitInput,
)
from apive.sources.activity import SourceActivityLease
from apive.sources.artifacts import SourceArtifactRevision
from apive.sources.projection import (
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitInventoryFilter,
    SourceUnitInventoryPage,
    SourceUnitRevision,
)
from apive.storage.database import Database

logger = logging.getLogger(__name__)

__all__ = ["SqliteRelationalStore"]


class SqliteRelationalStore:
    """The core row channel: Documents, Source projections, failures and projects."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_document(
        self,
        doc: DocumentRecord,
        *,
        require_configured_source: bool = False,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        await self._db.upsert_document(
            doc,
            require_configured_source=require_configured_source,
            source_activity=source_activity,
        )

    async def get_document(self, doc_id: str) -> DocumentRecord | None:
        return await self._db.get_document(doc_id)

    async def delete_projected_document(
        self,
        doc_id: str,
        *,
        source_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        await self._db.delete_projected_document(
            doc_id,
            source_id=source_id,
            source_activity=source_activity,
        )

    async def record_source_projection(
        self,
        projection: SourceProjection,
        *,
        unit_input: SourceUnitInput | None = None,
        source_activity: SourceActivityLease | None = None,
        scope_transition_id: str | None = None,
    ) -> None:
        await self._db.record_source_projection(
            projection,
            unit_input=unit_input,
            source_activity=source_activity,
            scope_transition_id=scope_transition_id,
        )

    async def get_source_projection(self, run_id: str) -> SourceProjection | None:
        return await self._db.get_source_projection(run_id)

    async def create_projection_scope_transition(self, transition):
        return await self._db.create_projection_scope_transition(transition)

    async def get_open_projection_scope_transition(self, source_id: str):
        return await self._db.get_open_projection_scope_transition(source_id)

    async def list_projection_scope_transitions(self, source_id: str, *, limit: int = 20):
        return await self._db.list_projection_scope_transitions(source_id, limit=limit)

    async def get_projection_scope_transition(self, transition_id: str):
        return await self._db.get_projection_scope_transition(transition_id)

    async def start_projection_scope_transition(self, transition_id: str, *, run_id: str):
        return await self._db.start_projection_scope_transition(transition_id, run_id=run_id)

    async def complete_projection_scope_transition(self, transition_id: str, *, run_id: str):
        return await self._db.complete_projection_scope_transition(transition_id, run_id=run_id)

    async def fail_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
        error: str,
        excluded_scopes_due: bool = False,
        listed_count: int | None = None,
    ):
        return await self._db.fail_projection_scope_transition(
            transition_id,
            run_id=run_id,
            error=error,
            excluded_scopes_due=excluded_scopes_due,
            listed_count=listed_count,
        )

    async def list_projection_scope_transition_member_doc_ids(self, transition_id: str) -> tuple[str, ...]:
        return await self._db.list_projection_scope_transition_member_doc_ids(transition_id)

    async def get_current_source_unit_revision(
        self,
        source_unit_id: str,
    ) -> SourceUnitRevision | None:
        return await self._db.get_current_source_unit_revision(source_unit_id)

    async def get_current_source_observation_revisions(
        self,
        source_unit_id: str,
    ) -> dict[str, SourceObservationRevision]:
        return dict(await self._db.get_current_source_observation_revisions(source_unit_id))

    async def get_source_observation_revisions(
        self,
        revision_ids: Collection[str],
    ) -> dict[str, SourceObservationRevision]:
        return dict(await self._db.get_source_observation_revisions(revision_ids))

    async def get_current_source_unit_projection(self, source_unit_id: str):
        return await self._db.get_current_source_unit_projection(source_unit_id)

    async def get_source_unit_revision_projection(self, source_unit_id: str, revision_id: str | None):
        return await self._db.get_source_unit_revision_projection(source_unit_id, revision_id)

    async def get_source_artifact_revision(
        self,
        observation_revision_id: str,
    ) -> SourceArtifactRevision | None:
        return await self._db.get_source_artifact_revision(observation_revision_id)

    async def find_source_unit_by_document_id(
        self,
        source_id: str,
        document_id: str,
        *,
        current_only: bool = False,
    ) -> SourceUnit | None:
        return await self._db.find_source_unit_by_document_id(
            source_id,
            document_id,
            current_only=current_only,
        )

    async def get_source_unit_input(self, source_unit_id: str) -> SourceUnitInput | None:
        return await self._db.get_source_unit_input(source_unit_id)

    async def list_document_source_unit_inputs(self, document_id: str) -> list[SourceUnitInput]:
        return await self._db.list_document_source_unit_inputs(document_id)

    async def list_source_unit_document_ids(
        self,
        source_unit_id: str,
    ) -> tuple[str, ...]:
        return await self._db.list_source_unit_document_ids(source_unit_id)

    async def list_current_source_unit_observation_ids(
        self,
        source_id: str,
    ) -> dict[str, tuple[str, ...]]:
        return await self._db.list_current_source_unit_observation_ids(source_id)

    async def list_current_document_artifacts(self, source_id: str) -> tuple[tuple[str, dict[str, Any]], ...]:
        return await self._db.list_current_document_artifacts(source_id)

    async def list_current_source_units(
        self,
        source_id: str,
    ) -> tuple[SourceUnit, ...]:
        return await self._db.list_current_source_units(source_id)

    async def list_current_source_units_page(
        self,
        source_id: str,
        *,
        filters: SourceUnitInventoryFilter,
        cursor: str | None = None,
        limit: int = 200,
    ) -> SourceUnitInventoryPage:
        return await self._db.list_current_source_units_page(
            source_id,
            filters=filters,
            cursor=cursor,
            limit=limit,
        )

    async def list_current_observation_holders(
        self,
        source_id: str,
        *,
        observation_type: str,
        provider_keys: Collection[str],
        locator_equals: Mapping[str, str],
    ) -> tuple[tuple[str, SourceUnit], ...]:
        return await self._db.list_current_observation_holders(
            source_id,
            observation_type=observation_type,
            provider_keys=provider_keys,
            locator_equals=locator_equals,
        )

    async def renew_source_activity(
        self,
        *,
        activity_id: str,
        capability: str | None = None,
        lease_seconds: int = 900,
    ) -> SourceActivityLease:
        return await self._db.renew_source_activity(
            activity_id=activity_id,
            capability=capability,
            lease_seconds=lease_seconds,
        )

    def is_transient_error(self, error: BaseException) -> bool:
        return self._db.is_transient_error(error)

    async def upsert_source_item_failure(
        self,
        failure: SourceItemFailure,
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        await self._db.upsert_source_item_failure(failure, source_activity=source_activity)

    async def list_source_item_failures(
        self,
        *,
        source_id: str | None = None,
    ) -> tuple[SourceItemFailure, ...]:
        return await self._db.list_source_item_failures(source_id=source_id)

    async def delete_source_item_failures(
        self,
        source_id: str,
        document_ids: Collection[str],
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        await self._db.delete_source_item_failures(source_id, document_ids, source_activity=source_activity)

    async def list_disabled_source_ids_for_user(self, user_id: str) -> list[str]:
        return await self._db.list_disabled_source_ids_for_user(user_id)

    async def create_project(self, *, key: str, name: str) -> Project:
        return await self._db.create_project(key=key, name=name)

    async def get_project(self, project_id: str) -> Project | None:
        return await self._db.get_project(project_id)

    async def list_projects(self) -> list[Project]:
        return await self._db.list_projects()

    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
    ) -> Project | None:
        return await self._db.update_project(project_id, name=name)

    async def list_project_item_ids(self, project_id: str) -> list[str]:
        return await self._db.list_project_item_ids(project_id)

    async def list_sources_released_by_project_deletion(self, project_id: str) -> list[str]:
        return await self._db.list_sources_released_by_project_deletion(project_id)

    async def commit_project_deletion(self, project_id: str, affected_ids: Sequence[str]) -> list[str]:
        return await self._db.commit_project_deletion(project_id, affected_ids)

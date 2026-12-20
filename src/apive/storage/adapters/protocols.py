"""Storage adapter protocols: the narrow contracts the core binds to.

RelationalStore is the core's source-of-truth rows, PassageStore and the
passage vector protocols are the Source Passage channels, and VectorStore is
an embedding collection. A module that keeps rows of its own declares its
protocols itself (OSS ADR 0062). Enforcement is each adapter's job, never the
caller's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Collection, Mapping, Protocol, Sequence, runtime_checkable

from apive.models import (
    DocumentRecord,
    Project,
    SourceUnitInput,
)
from apive.sources.item_failures import SourceItemFailure
from apive.sources.projection import (
    ProjectionScopeTransition,
    SourceObservationRevision,
    SourceProjection,
    SourceUnit,
    SourceUnitInventoryFilter,
    SourceUnitInventoryPage,
    SourceUnitRevision,
)
from apive.sources.artifacts import SourceArtifactRevision
from apive.storage.filters import SourceFilter, SearchTimeRange
from apive.sources.activity import SourceActivityLease
from apive.storage.adapters.context import AccessScope


STORAGE_BIND_CHUNK_SIZE = 500
"""Shared conservative bind-set size used inside relational adapters."""


@runtime_checkable
class RelationalStore(Protocol):
    """The core's source-of-truth rows: Documents, Source projections, item failures and projects.

    Bound to one datastore at construction. Row writes stay inside the
    Database methods: this protocol delegates to them rather than relocating
    their SQL, so a caller never reaches a database connection directly.
    """

    async def list_disabled_source_ids_for_user(self, user_id: str) -> list[str]: ...
    async def upsert_document(
        self,
        doc: DocumentRecord,
        *,
        require_configured_source: bool = False,
        source_activity: SourceActivityLease | None = None,
    ) -> None: ...
    async def get_document(self, doc_id: str) -> DocumentRecord | None: ...
    async def delete_projected_document(
        self,
        doc_id: str,
        *,
        source_id: str,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Remove one Source's copy of a Document it no longer holds.

        The stored input of the Source's Units that no longer hold the
        Document is removed and its objects queued for cleanup. The shared
        Document row stays while another Source holds it or names it as
        Memory provenance.
        """
        ...

    async def record_source_projection(
        self,
        projection: SourceProjection,
        *,
        unit_input: SourceUnitInput | None = None,
        source_activity: SourceActivityLease | None = None,
        scope_transition_id: str | None = None,
    ) -> None:
        """Persist one projection atomically; revisions are immutable.

        ``unit_input`` is recorded as the stored input of the projected Unit
        revision in the same transaction, unless a later revision of the Unit
        is already current.

        ``scope_transition_id`` names the open Projection Scope transition the
        commit belongs to. The same transaction records the committed Document
        as one of its members: one row per ``(transition, doc_id)``, holding
        ``unit_input``'s Unit revision, replaced when the Document commits
        again. The commit is refused when the transition is no longer open
        (``pending``, ``running`` or ``failed``). A tombstone records no
        member. For example, a run of transition ``t1`` that commits
        ``doc-a`` passes ``scope_transition_id="t1"``, and
        ``list_projection_scope_transition_member_doc_ids("t1")`` then
        includes ``doc-a``.

        Observation Revisions are content-addressed: a projected revision whose
        id is stored keeps the stored row, and only its identity (Observation,
        semantic hash, Evidence Representation Profile, from which its id is
        derived) must match, otherwise ``ProjectionIdentityConflict`` is raised.
        A new revision is stored under one of its contract's
        ``declared_representation_profiles``: the shared projector chooses the
        profile, and the store refuses one its contract does not register. The
        one permitted change to a stored Observation Revision: when it was
        recorded without ``observed_at`` and the projection gives one, the time
        is written once. A stored ``observed_at`` is never replaced.
        """
        ...
    async def get_source_projection(self, run_id: str) -> SourceProjection | None: ...
    async def get_current_source_unit_revision(
        self,
        source_unit_id: str,
    ) -> SourceUnitRevision | None: ...
    async def get_current_source_observation_revisions(
        self,
        source_unit_id: str,
    ) -> Mapping[str, SourceObservationRevision]: ...
    async def get_source_observation_revisions(
        self,
        revision_ids: Collection[str],
    ) -> Mapping[str, SourceObservationRevision]:
        """Return the stored Observation Revisions among these ids, keyed by id."""
        ...
    async def get_current_source_unit_projection(
        self,
        source_unit_id: str,
    ) -> SourceProjection | None: ...
    async def get_source_unit_revision_projection(
        self, source_unit_id: str, revision_id: str | None,
    ) -> SourceProjection | None: ...
    async def get_source_artifact_revision(
        self,
        observation_revision_id: str,
    ) -> SourceArtifactRevision | None: ...
    async def find_source_unit_by_document_id(
        self,
        source_id: str,
        document_id: str,
        *,
        current_only: bool = False,
    ) -> SourceUnit | None: ...
    async def get_source_unit_input(self, source_unit_id: str) -> SourceUnitInput | None:
        """The stored input of the Unit's current revision, or ``None`` when that revision has none."""
        ...
    async def list_document_source_unit_inputs(self, document_id: str) -> list[SourceUnitInput]:
        """The current stored input of every Source Unit that holds the Document, newest first."""
        ...
    async def list_source_unit_document_ids(
        self,
        source_unit_id: str,
    ) -> tuple[str, ...]: ...
    async def list_current_source_unit_observation_ids(
        self,
        source_id: str,
    ) -> dict[str, tuple[str, ...]]: ...
    async def list_current_document_artifacts(self, source_id: str) -> tuple[tuple[str, dict[str, Any]], ...]:
        """The current binary Artifacts of the Source's current Documents, as (document id, metadata)."""
        ...
    async def list_current_source_units(
        self,
        source_id: str,
    ) -> tuple[SourceUnit, ...]: ...
    async def list_current_source_units_page(
        self,
        source_id: str,
        *,
        filters: SourceUnitInventoryFilter,
        cursor: str | None = None,
        limit: int = 200,
    ) -> SourceUnitInventoryPage: ...
    async def list_current_observation_holders(
        self,
        source_id: str,
        *,
        observation_type: str,
        provider_keys: Collection[str],
        locator_equals: Mapping[str, str],
    ) -> tuple[tuple[str, SourceUnit], ...]:
        """The current Source Units holding a current Observation of this type, paired with its provider key."""
        ...
    async def create_projection_scope_transition(
        self,
        transition: ProjectionScopeTransition,
    ) -> ProjectionScopeTransition: ...
    async def get_open_projection_scope_transition(
        self,
        source_id: str,
    ) -> ProjectionScopeTransition | None: ...
    async def list_projection_scope_transitions(
        self,
        source_id: str,
        *,
        limit: int = 20,
    ) -> list[ProjectionScopeTransition]: ...
    async def get_projection_scope_transition(
        self,
        transition_id: str,
    ) -> ProjectionScopeTransition | None:
        """The transition with this id, whatever its status; ``None`` when there is none.

        A transition that superseded another names it in
        ``predecessor_transition_id``, so the chain is walked one id at a time.
        """
        ...
    async def start_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
    ) -> ProjectionScopeTransition: ...
    async def complete_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
    ) -> ProjectionScopeTransition:
        """Apply the transition held by ``run_id``; its member rows are deleted in the same transaction.

        The caller decides that the transition is complete. A transition that
        is not ``running`` under ``run_id`` raises ``ValueError``.
        """
        ...
    async def fail_projection_scope_transition(
        self,
        transition_id: str,
        *,
        run_id: str,
        error: str,
        excluded_scopes_due: bool = False,
        listed_count: int | None = None,
    ) -> ProjectionScopeTransition:
        """Mark the transition held by ``run_id`` failed; it stays open and keeps its member rows.

        ``excluded_scopes_due`` records whether the run reached the step that
        lists the excluded scopes; completion and supersession clear it.
        ``listed_count`` is how many items the run's complete listing of the
        target scope holds. ``None``, for a run that did not list it in full,
        keeps the stored count, so Source health shows the latest progress.
        """
        ...
    async def list_projection_scope_transition_member_doc_ids(
        self,
        transition_id: str,
    ) -> tuple[str, ...]:
        """The Documents committed under the transition, in doc id order; empty once it is closed."""
        ...
    async def renew_source_activity(
        self,
        *,
        activity_id: str,
        capability: str | None = None,
        lease_seconds: int = 900,
    ) -> SourceActivityLease: ...
    def is_transient_error(self, error: BaseException) -> bool:
        """Whether one of this adapter's own driver errors may succeed when the work runs again.

        The adapter owns this classification for the driver it binds: a lock or
        busy timeout, a deadlock rollback or a lost connection is transient. An
        error of any other type, or a driver error that repeats for the same
        statement, is not.
        """
        ...

    async def upsert_source_item_failure(
        self,
        failure: SourceItemFailure,
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Insert the failure ledger row, or replace the Document's row in its Source.

        With ``source_activity``, the write commits only while that Source
        activity lease is current, and raises ``SourceActivityConflict``
        otherwise.
        """
        ...

    async def list_source_item_failures(
        self,
        *,
        source_id: str | None = None,
    ) -> tuple[SourceItemFailure, ...]:
        """The ledger rows of one Source, or of every Source, ordered by Source and Document."""
        ...

    async def delete_source_item_failures(
        self,
        source_id: str,
        document_ids: Collection[str],
        *,
        source_activity: SourceActivityLease | None = None,
    ) -> None:
        """Delete the ledger rows of these Documents of the Source; a Document without a row is ignored.

        ``source_activity`` fences the delete as it fences an upsert.
        """
        ...

    async def create_project(self, *, key: str, name: str) -> Project: ...
    async def get_project(self, project_id: str) -> Project | None: ...
    async def list_projects(self) -> list[Project]: ...
    async def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
    ) -> Project | None:
        """Rename a project.

        An unknown id returns `None`; a call with no fields returns the
        project unchanged. Reserved keys (SHARED, UNSORTED) raise
        `ValueError` whenever a field is supplied.
        """
        ...

    async def list_project_item_ids(self, project_id: str) -> list[str]:
        """Return the ids of the storage participants' items filed under a project.

        Pairs with `commit_project_deletion`. The handler reads the
        affected ids first, has the modules move their projections such as
        vectors to UNSORTED, then commits the relational rebucket. Reserved keys (SHARED, UNSORTED) raise `ValueError`;
        an unknown id raises `LookupError`.
        """
        ...

    async def list_sources_released_by_project_deletion(self, project_id: str) -> list[str]:
        """Return the ids of the Sources that deleting the project releases.

        The same rule `commit_project_deletion` applies, so the count an
        admin confirms is the set the deletion changes. Reserved keys
        (SHARED, UNSORTED) raise `ValueError`; an unknown id raises
        `LookupError`.
        """
        ...

    async def commit_project_deletion(self, project_id: str, affected_ids: Sequence[str]) -> list[str]:
        """Rebucket the named memories to UNSORTED, release the binding of
        every Source that names the project, and drop the project row, in
        one transaction.

        `affected_ids` is the same id list the caller already moved on
        the vector side, so the relational rebucket touches exactly the
        rows the vector channel touched. The released Sources are chosen
        and rewritten by `released_project_bindings`, read under the
        transaction's lock: a fixed binding to the project is removed, a
        field binding drops its mappings to the project and its default
        moves to UNSORTED if it pointed there. A retired Source sends no
        memories, and a binding that is not a JSON object routes none to
        the project; both are left as stored. Returns the ids of the
        released Sources. Reserved keys (SHARED, UNSORTED) raise
        `ValueError`.
        """
        ...


@dataclass(frozen=True, slots=True)
class RangeRef:
    """A position in one Observation revision: the start of an Evidence reference's range.

    ``range_start`` is ``None`` for a reference with no range.
    """

    observation_revision_id: str
    range_start: int | None


@dataclass(frozen=True, slots=True)
class PassageRecord:
    """One stored Source Passage, with the Unit title it is indexed under."""

    id: str
    source_id: str
    source_unit_id: str
    observation_id: str
    observation_revision_id: str
    ordinal: int
    title: str
    heading_path: tuple[str, ...]
    body: str
    document_time: str | None
    visibility: str
    owner_user_id: str | None
    project_key: str


@dataclass(frozen=True, slots=True)
class DocumentAttachment:
    """A file stored with a document, such as an image on a page.

    ``revision_id`` is the current revision of the binary Artifact that holds
    it. ``name`` is its file name and ``key`` its provider's key for it, such
    as an attachment id, a file key or a repository path: the document's text
    names it by one of them.
    """

    revision_id: str
    name: str
    key: str


@dataclass(frozen=True, slots=True)
class StoredDocument:
    """One stored document: a Source Unit as its Source last stored it.

    ``title`` is the document's one-line title and ``source_url`` the address
    its Source recorded, empty when the provider gives none. ``modified_at``
    is when the provider last changed it. A Unit whose current revision holds
    no stored input has its Unit Title's values as title, and neither an
    address nor a time. ``attachments`` are the files currently stored with
    it, in name order.
    """

    source_unit_id: str
    source_id: str
    source_type: str
    title: str
    source_url: str
    modified_at: str | None
    attachments: tuple[DocumentAttachment, ...] = ()


@dataclass(frozen=True, slots=True)
class DocumentPassage:
    """A passage with what places it in its document: the Observation it was read from."""

    record: PassageRecord
    observation_type: str
    provider_key: str


@runtime_checkable
class PassageStore(Protocol):
    """The reads of Source Passages that search makes, each under the caller's scope.

    Only each adapter's own transactions write passages; no write is part of
    this protocol.
    """

    async def search_bm25(
        self,
        query: str,
        scope: AccessScope,
        *,
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange | None,
        limit: int,
    ) -> list[tuple[str, float]]:
        """The ``limit`` passages the caller may read that rank best by BM25 over title, heading path and body.

        Terms are those of ``apive.storage.passage_terms``: the query's
        terms match any-of, each weighing once for every query word stemmed
        to it. BM25 weighs the three fields equally,
        with k1 1.2 and b 0.75, and reads its term and length statistics over
        every stored passage, whoever may read it, as SQLite FTS5's ``bm25()``
        does. Scores compare only within one answer, to 9 decimal places, so
        sums that differ only by floating-point rounding tie. Break ties by
        original document time descending (unknown last), then passage id
        ascending, before the limit. The order is authoritative for fusion.
        The Source and time facets apply before the limit, so fewer than
        ``limit`` passages come back only when no more match; a facet a
        passage does not carry (a repository, or the Memory update time)
        admits no passage.
        """
        ...

    async def get_many(
        self,
        passage_ids: Sequence[str],
        scope: AccessScope,
        *,
        source_filter: SourceFilter | None = None,
        time_range: SearchTimeRange | None = None,
    ) -> dict[str, PassageRecord]:
        """The passages of ``passage_ids`` the caller may read and the facets admit, by id."""
        ...

    async def passages_for_ranges(self, refs: Sequence[RangeRef], scope: AccessScope) -> dict[RangeRef, str]:
        """The passage each position falls in, among the passages the caller may read.

        A position maps to the passage whose range contains it, the first piece
        where pieces of one unit share a range; else to the passage whose range
        starts next after it; else to the revision's first passage. A reference
        with no range maps to the first passage. A revision with no stored
        passages, because it is not current, maps nothing.
        """
        ...

    async def documents(self, source_unit_ids: Sequence[str], scope: AccessScope) -> dict[str, StoredDocument]:
        """The documents of ``source_unit_ids`` whose Source the caller may read, by Source Unit id."""
        ...

    async def documents_by_address(self, address_keys: Sequence[str], scope: AccessScope) -> list[StoredDocument]:
        """The documents stored under one of ``address_keys`` whose Source the caller may read, newest copy first.

        Keys are those of ``apive.source_types.address_keys``.
        """
        ...

    async def document_passages(self, source_unit_id: str, scope: AccessScope) -> list[DocumentPassage]:
        """Every passage of one document the caller may read, in no set order."""
        ...


@dataclass(frozen=True, slots=True)
class PassageVectorItem:
    """What one passage's vector is made from: its embedding text, and the metadata a vector query filters on."""

    passage_id: str
    text: str
    metadata: dict[str, str | float]


@dataclass(frozen=True, slots=True)
class PassageVectorTask:
    """One passage's due vector work, and how many attempts at it have failed."""

    passage_id: str
    attempts: int


@runtime_checkable
class PassageVectorOutbox(Protocol):
    """The passage vector work a store keeps, as the passage vector drain reads and settles it.

    Every write that changes what a passage's vector is made from queues the
    passage. Settling a task leaves it pending when a write queued it again
    after ``read_at``, so the next slice delivers the newer state.
    """

    async def ready_vector_tasks(self, *, limit: int, max_attempts: int) -> list[PassageVectorTask]:
        """The passages whose vector work is due, oldest first: pending, or failed with attempts left and its backoff over."""
        ...

    def read_time(self) -> str:
        """The time stamp the outbox compares with, taken before passages are read."""
        ...

    async def vector_items(self, passage_ids: Sequence[str]) -> list[PassageVectorItem]:
        """The vector input of each stored passage of ``passage_ids``; a deleted passage has none."""
        ...

    async def complete_vector_tasks(self, passage_ids: Sequence[str], *, read_at: str) -> None:
        """Record the vector work of ``passage_ids`` as done, unless a write queued it again since ``read_at``."""
        ...

    async def fail_vector_task(self, passage_id: str, *, error: str, next_attempt_at: str, read_at: str) -> None:
        """Record a failed attempt at one passage's vector work, unless a write queued it again since ``read_at``."""
        ...


@runtime_checkable
class PassageVectorStore(Protocol):
    """The passage collection of the vector index in use, as search reads it."""

    async def query(
        self,
        embedding: Sequence[float],
        scope: AccessScope,
        limit: int,
        *,
        source_filter: SourceFilter | None,
        time_range: SearchTimeRange | None,
    ) -> list[tuple[str, float]]:
        """The passages nearest ``embedding`` that the caller's visibility, project mode and facets admit, best first.

        Equal similarities use the same document time and id order as
        ``PassageStore.search_bm25``. Apply the order and every bound before ``limit``.
        Source readability is not applied here; the caller checks every
        candidate against relational truth.
        """
        ...

    async def get_embeddings(self, passage_ids: Sequence[str]) -> dict[str, list[float]]:
        """The stored vectors of ``passage_ids``; a passage without a vector is left out."""
        ...


@runtime_checkable
class VectorStore(Protocol):
    """Embedding channel. It owns every distance/score conversion so no
    caller ever assumes cosine: similarity() maps native distance to [0, 1],
    and within_dedup_threshold() decides whether a returned score is close
    enough to be a duplicate against a configured distance threshold.

    distance_metric is a declared label used only by a calibration check to
    assert thresholds match the metric. There is no metric-enum machinery:
    the single in-scope implementation is cosine.

    An index holds the vectors of one embedding model. index_fingerprint()
    names that model's vector space, recorded once for the whole index.
    """

    distance_metric: str

    async def index_fingerprint(self) -> str | None:
        """The fingerprint of the Embedding Profile the index was built with.

        The caller embeds for the index only with an Embedding Runtime of the
        same fingerprint. ``None`` means the index records none, and then no
        check is made.
        """
        ...

    def similarity(self, distance: float) -> float: ...
    def within_dedup_threshold(self, distance_threshold: float, score: float) -> bool: ...
    async def upsert(
        self,
        ids: Sequence[str],
        embeddings: Sequence[Sequence[float]],
        metadatas: Sequence[dict[str, Any]],
    ) -> None: ...
    async def delete(self, ids: Sequence[str]) -> None: ...
    async def get_record(self, item_id: str) -> dict[str, Any] | None: ...

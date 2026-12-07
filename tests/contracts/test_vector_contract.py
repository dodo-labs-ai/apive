"""Vector store contract.

The base class is parameterized by an ``AdaptersFactory`` and reads against
``ContractAdapters.vector`` only. Distance-to-similarity, dedup-threshold,
and round-trip behavior are uniform across adapters; the suite never
asserts on absolute ranking quality, only on the conversions the protocol
itself owns. A module that queries a vector corpus runs its own contract
for the filtering its queries apply.
"""

from __future__ import annotations

import pytest

from apive.storage.adapters.protocols import VectorStore

from tests.contracts._support import (
    AdaptersFactory,
    ContractAdapters,
    DEFAULT_EMBEDDING,
    FactoryResult,
)

METADATA = {"visibility": "workspace", "project_key": "UNSORTED", "status": "active"}


class VectorStoreContract:
    """Subclass and override ``adapters_factory`` to bind a concrete adapter."""

    @pytest.fixture
    def adapters_factory(self) -> AdaptersFactory:  # pragma: no cover - subclass override
        raise NotImplementedError(
            "Subclass must override adapters_factory with an async callable that returns FactoryResult"
        )

    @pytest.fixture
    async def adapters(self, adapters_factory: AdaptersFactory) -> ContractAdapters:
        result: FactoryResult = await adapters_factory()
        try:
            yield result.adapters
        finally:
            await result.teardown()

    # -- Protocol conformance -----------------------------------------------

    def test_satisfies_vector_store_protocol(self, adapters: ContractAdapters) -> None:
        assert isinstance(adapters.vector, VectorStore)

    def test_declares_a_distance_metric(self, adapters: ContractAdapters) -> None:
        assert isinstance(adapters.vector.distance_metric, str)
        assert adapters.vector.distance_metric

    # -- Index identity -------------------------------------------------------

    async def test_reports_the_fingerprint_its_index_was_built_with(self, adapters: ContractAdapters) -> None:
        # None says the index records no fingerprint. Any other answer names
        # one vector space and does not change between two calls.
        fingerprint = await adapters.vector.index_fingerprint()
        assert fingerprint is None or (isinstance(fingerprint, str) and fingerprint)
        assert await adapters.vector.index_fingerprint() == fingerprint

    # -- Distance-to-score conversions --------------------------------------

    def test_similarity_is_floored_at_zero(self, adapters: ContractAdapters) -> None:
        # A distance past the metric's max range must not yield a negative
        # similarity; rank fusion treats negatives as meaningless.
        assert adapters.vector.similarity(99.0) >= 0.0

    def test_similarity_is_monotonic_decreasing_in_distance(self, adapters: ContractAdapters) -> None:
        v = adapters.vector
        a = v.similarity(0.1)
        b = v.similarity(0.4)
        c = v.similarity(0.9)
        assert a >= b >= c

    def test_within_dedup_threshold_owns_the_distance_comparison(self, adapters: ContractAdapters) -> None:
        v = adapters.vector
        # A score that is above (1 - threshold) is within the dedup
        # threshold; one that is below is not. Exact distances are
        # backend-specific, but this band-around-the-edge property holds
        # for any monotonic distance-to-score.
        threshold = 0.08
        # similarity(0) is the maximum-possible score; that is always
        # within any positive dedup threshold.
        assert v.within_dedup_threshold(threshold, v.similarity(0.0)) is True
        # A score that maps from a distance well past the threshold must
        # not be flagged as a duplicate.
        assert v.within_dedup_threshold(threshold, v.similarity(0.5)) is False

    # -- Round-trip ---------------------------------------------------------

    async def test_get_record_returns_none_for_missing_id(self, adapters: ContractAdapters) -> None:
        assert await adapters.vector.get_record("does-not-exist") is None

    # -- Visibility filtering on query -------------------------------------

    async def test_upsert_then_get_record_round_trips_metadata(self, adapters: ContractAdapters) -> None:
        await adapters.vector.upsert(["v1"], [list(DEFAULT_EMBEDDING)], [dict(METADATA)])
        record = await adapters.vector.get_record("v1")
        assert record is not None
        metadata = dict(record["metadata"])
        # Adapters may stamp implementation-private keys (e.g. an embedding
        # hash); the contract only asserts on the keys the caller wrote.
        for key, expected in METADATA.items():
            assert metadata.get(key) == expected

    async def test_delete_removes_the_record(self, adapters: ContractAdapters) -> None:
        await adapters.vector.upsert(["v1"], [list(DEFAULT_EMBEDDING)], [dict(METADATA)])
        await adapters.vector.delete(["v1"])
        assert await adapters.vector.get_record("v1") is None

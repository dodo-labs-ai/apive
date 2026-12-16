"""The facts one source type declares for shared code to read."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from apive.source_types.addresses import web_address
from apive.source_types.config import SourceConfigPolicy

if TYPE_CHECKING:
    from apive.conversations.port import ConversationProvider
    from apive.genes.base import Gene
    from apive.genes.family import CollectionFamilyKind
    from apive.source_adapters.contracts import CanonicalRecordSchema
    from apive.sources.projection import EvidenceRepresentationProfile


def load_reference(reference: str) -> Any:
    """Import the attribute a ``"module:name"`` reference names."""

    module_name, _, attribute = reference.partition(":")
    if not module_name or not attribute:
        raise ValueError(f"source type reference must be 'module:name': {reference!r}")
    return getattr(importlib.import_module(module_name), attribute)


def _frozen(mapping: Mapping[Any, Any]) -> Mapping[Any, Any]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class LocalAgentCollection:
    """How the owner's local agent collects a conversation Source of this type.

    ``operation`` is the job the agent runs. ``job_config_fields`` are the
    configuration fields the job hands the agent, after
    ``job_config_defaults`` fills what an older configuration leaves out.
    ``collects`` says whether one configuration is collected by the agent.
    A document Source runs on a device through its executor instead.
    """

    operation: str
    job_config_fields: frozenset[str]
    collects: Callable[[Mapping[str, Any]], bool] = lambda _config: True
    job_config_defaults: Callable[[dict[str, Any]], dict[str, Any]] | None = None


@dataclass(frozen=True)
class ConversationProviderReference:
    """How a conversation source type's device executor opens its provider.

    ``provider`` is the provider class, checked at startup for the members of
    the conversation provider port. ``factory`` is an async context manager
    factory, called with the job's configuration, that opens the provider and
    releases it when the collection ends; Teams validates its session first
    and closes its client after. Either is a class or callable, or a
    ``"module:name"`` reference imported on first use.
    """

    provider: str | type
    factory: str | Callable[[Mapping[str, Any]], AbstractAsyncContextManager[ConversationProvider]]

    def provider_class(self) -> type:
        return self.provider if isinstance(self.provider, type) else load_reference(self.provider)

    def factory_function(self) -> Callable[[Mapping[str, Any]], AbstractAsyncContextManager[ConversationProvider]]:
        return load_reference(self.factory) if isinstance(self.factory, str) else self.factory

    def open(self, job_config: Mapping[str, Any]) -> AbstractAsyncContextManager[ConversationProvider]:
        """Open the provider for one device collection; a job that replays an evaluation snapshot set opens its snapshot provider."""

        from apive.evals.source_snapshots import open_snapshot_provider, snapshot_reference

        reference = snapshot_reference(job_config)
        if reference is not None:
            return open_snapshot_provider(self.provider_class(), reference)
        return self.factory_function()(job_config)


SOURCE_EXECUTOR_SERVER = "server"
"""The executor that reaches a document Source's provider from the server."""

SOURCE_EXECUTOR_DEVICE = "device"
"""The executor that reaches a document Source's provider from its execution device, one device of its execution
owner (ADR 0058)."""

SOURCE_EXECUTORS = frozenset({SOURCE_EXECUTOR_SERVER, SOURCE_EXECUTOR_DEVICE})
"""Every executor a document Source can have; a document type runs on both unless it declares fewer."""


@dataclass(frozen=True)
class SourceTypeDescriptor:
    """Every per-type fact shared sync, projection, configuration and store code reads.

    ``gene`` is the Gene class, or a ``"module:Class"`` reference imported on
    first use. ``scope_fields`` are the configuration fields that change which
    Units the Source projects. ``scope_defaults`` gives the value an absent
    scope field means, so a scope stored before the field existed reads the
    same as one that sets the default: declare a default only for a field
    whose absence and default already canonicalize alike, or every stored
    scope without it changes. ``canonical_scope`` drops the fields a
    configured mode leaves unused. ``project_native`` turns one fetched item into Units and
    Observations; a type without one is projected generically, with partial
    coverage. ``evidence_profiles`` names the profile each Observation type is
    read under; ``alternative_evidence_profiles`` names the other profiles the
    adapter may choose for one Observation of that type, such as by a file's
    extension. ``acquisition_contract`` is a
    document type's acquisition contract: an integer that changes whenever
    what the Gene's acquisition returns changes in a way its interpretation
    depends on, or the site a device names for the type's token
    (``credential_site_field``) changes, so a device acquires a type's runs
    only while its contract equals the server's (ADR 0058). A detail that
    interpretation reads where it is present and does without where it is not,
    as a Confluence page's ``mention_names``, changes no contract. ``executors`` is
    the set of executors a document type's acquisition can run on, from
    :data:`SOURCE_EXECUTORS`; a type whose items exist only on the owner's
    machine declares the device alone. Configure offers the choice from it; a
    conversation type's collection is its ``local_agent`` and leaves it
    unread.
    ``device_location_fields`` are the configuration fields that name a
    folder on a device Source's execution device: the device is ready for the
    Source only while each names an existing, readable folder there, and the
    form picks them with that device's folder picker. ``credential_site_field``
    is the configuration field whose URL names the site the type's token
    belongs to, one of its ``namespace_fields`` so a Source's site never
    changes: the device Sources of the type at that URL's origin share one
    token on a device, and a type without it holds each token per Source.
    ``config`` checks and prepares the
    Source's configuration. ``conversation_provider`` opens a conversation
    type's provider on the device. ``normalize_address`` gives the one form
    that spellings of a document's provider address share, or ``None`` for an
    address that names no document of the type
    (:mod:`apive.source_types.addresses`). ``author_headings`` maps
    the framing label that names a record's author to the heading its passages
    read under, with ``{}`` for the name, and ``created_labels`` holds the
    framing labels of a record's creation time, which orders it.
    """

    source_type: str
    gene: str | type[Gene]
    unit_noun: str = "item"
    namespace_fields: tuple[str, ...] = ()
    scope_fields: tuple[str, ...] = ()
    scope_defaults: Mapping[str, object] = field(default_factory=dict)
    canonical_scope: Callable[[dict[str, object]], dict[str, object]] | None = None
    project_native: Callable[..., Any] | None = None
    evidence_profiles: Mapping[str, EvidenceRepresentationProfile] = field(default_factory=dict)
    alternative_evidence_profiles: Mapping[str, frozenset[EvidenceRepresentationProfile]] = field(default_factory=dict)
    legacy_evidence_profiles: Mapping[str, EvidenceRepresentationProfile] = field(default_factory=dict)
    record_schemas: Mapping[tuple[str, int], CanonicalRecordSchema] = field(default_factory=dict)
    local_agent: LocalAgentCollection | None = None
    acquisition_contract: int | None = None
    executors: frozenset[str] = SOURCE_EXECUTORS
    device_location_fields: tuple[str, ...] = ()
    credential_site_field: str | None = None
    config: SourceConfigPolicy = field(default_factory=SourceConfigPolicy)
    conversation_provider: ConversationProviderReference | None = None
    normalize_address: Callable[[str], str | None] = web_address
    author_headings: Mapping[str, str] = field(default_factory=dict)
    created_labels: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.credential_site_field is not None and self.credential_site_field not in self.namespace_fields:
            raise ValueError(f"{self.source_type} names a credential site field that is not a namespace field")
        if set(self.scope_defaults) - set(self.scope_fields):
            raise ValueError(f"{self.source_type} declares a default for a field that is not a scope field")
        object.__setattr__(self, "scope_defaults", _frozen(self.scope_defaults))
        object.__setattr__(self, "evidence_profiles", _frozen(self.evidence_profiles))
        if set(self.alternative_evidence_profiles) - set(self.evidence_profiles):
            raise ValueError(f"{self.source_type} declares an alternative profile for an undeclared Observation type")
        object.__setattr__(self, "alternative_evidence_profiles", _frozen(self.alternative_evidence_profiles))
        object.__setattr__(self, "legacy_evidence_profiles", _frozen(self.legacy_evidence_profiles))
        object.__setattr__(self, "record_schemas", _frozen(self.record_schemas))

    def gene_class(self) -> type[Gene]:
        return self.gene if isinstance(self.gene, type) else load_reference(self.gene)

    @property
    def family(self) -> CollectionFamilyKind:
        """The collection family its Gene's base class names.

        The source-type contract refuses a Gene of neither family, so every
        registered type has one; a descriptor whose Gene has none raises
        ``ValueError``.
        """

        from apive.genes.family import gene_family

        gene_cls = self.gene_class()
        family = gene_family(gene_cls)
        if family is None:
            raise ValueError(f"{self.source_type}: {gene_cls.__name__} belongs to no collection family")
        return family

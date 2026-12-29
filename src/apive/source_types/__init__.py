"""One descriptor per source type.

A source type's facts live beside it, in one descriptor: its Gene, how its
items project into Source Units, which configuration fields name its provider
and its scope, how the local agent collects it, and what its artifacts need.
Shared code reads the descriptor and never branches on a source type string.

Built-in types register when this package loads. A built-in that fails to load
fails the import, so a broken connector is never silently missing.
"""

from __future__ import annotations

import importlib

from apive.source_types.addresses import ADDRESS_KEY_MAX_LENGTH
from apive.source_types.config import SourceConfigPolicy
from apive.source_types.descriptor import (
    SOURCE_EXECUTOR_DEVICE,
    SOURCE_EXECUTOR_SERVER,
    SOURCE_EXECUTORS,
    ConversationProviderReference,
    LocalAgentCollection,
    SourceTypeDescriptor,
    load_reference,
)

__all__ = [
    "SOURCE_EXECUTORS",
    "SOURCE_EXECUTOR_DEVICE",
    "SOURCE_EXECUTOR_SERVER",
    "ConversationProviderReference",
    "LocalAgentCollection",
    "SourceConfigPolicy",
    "SourceTypeDescriptor",
    "address_key",
    "address_keys",
    "load_reference",
    "register_source_type",
    "registered_source_types",
    "source_type_descriptor",
]

_BUILTIN_SOURCE_TYPES = (
    "confluence",
    "documentation_website",
    "feishu",
    "github_repo",
    "jira",
    "linear",
    "local_markdown",
    "notion",
    "teams",
)

_DESCRIPTORS: dict[str, SourceTypeDescriptor] = {}


def register_source_type(descriptor: SourceTypeDescriptor) -> SourceTypeDescriptor:
    """Register one source type; a second descriptor for the same type is refused.

    Registration belongs to import time: the evidence-representation and
    local-agent tables are built from the registry when their modules load.
    Built-in types register when this package loads.
    """

    key = descriptor.source_type
    if not key or key != key.strip().lower():
        raise ValueError(f"source type must be a lowercase name: {descriptor.source_type!r}")
    existing = _DESCRIPTORS.get(key)
    if existing is not None and existing is not descriptor:
        raise ValueError(f"source type {key!r} is already registered")
    _DESCRIPTORS[key] = descriptor
    return descriptor


def source_type_descriptor(source_type: object) -> SourceTypeDescriptor | None:
    """The descriptor of a registered source type, or ``None`` for an unknown one.

    The name must match exactly; a caller that accepts loose input normalizes it first.
    """

    return _DESCRIPTORS.get(source_type) if isinstance(source_type, str) else None


def registered_source_types() -> tuple[SourceTypeDescriptor, ...]:
    """Every registered descriptor, ordered by source type."""

    return tuple(_DESCRIPTORS[key] for key in sorted(_DESCRIPTORS))


def address_key(source_type: str, url: str) -> str | None:
    """What a store indexes ``url``, the provider address of a ``source_type`` document, under.

    The type is part of the key, so an address normalised by one type's rule
    never meets a document of another.
    """

    descriptor = source_type_descriptor(source_type)
    address = descriptor.normalize_address(url) if descriptor is not None else None
    key = f"{source_type}:{address}" if address else None
    return key if key is not None and len(key) <= ADDRESS_KEY_MAX_LENGTH else None


def address_keys(url: str) -> tuple[str, ...]:
    """Every key a document at ``url`` can be indexed under, one per source type that reads the address."""

    keys = (address_key(descriptor.source_type, url) for descriptor in registered_source_types())
    return tuple(key for key in keys if key is not None)


for _name in _BUILTIN_SOURCE_TYPES:
    register_source_type(importlib.import_module(f"{__name__}.{_name}").DESCRIPTOR)

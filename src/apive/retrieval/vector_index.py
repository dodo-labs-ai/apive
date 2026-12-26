"""The vector index: the Chroma collections that hold the vectors in use.

The database records each physical index once, with the fingerprint of the
Embedding Profile it was built with, and marks one of them as in use. An index
holds one collection per corpus its edition registers
(``apive.storage.vector_corpora``): the Source Passage vectors, and the Memory vectors
where the edition has Memories, which one query embedding serves.
``open_vector_index`` is the one way to a collection: it returns the
collection of the index in use together with its fingerprint, so whoever
embeds for it can tell whether its vectors belong there.

An installation starts without a recorded index. Its first one is settled the
first time the Embedding Profile in use is known: the Memory collection of an
installation that already has vectors is adopted when those vectors have the
profile's length and the edition has a Memory corpus, and any other
installation gets a new, empty index.
Vectors of another length cannot be adopted; that installation has no index
in use until one is rebuilt, and they are deleted once it has one.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import threading
import uuid
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import chromadb
import numpy as np
from chromadb.errors import NotFoundError

from apive.llm.embedding_profile import EmbeddingProfile
from apive.storage.vector_corpora import MEMORY_CORPUS, adopted_collection_name, collection_name_for

if TYPE_CHECKING:
    from apive.storage.database import Database

logger = logging.getLogger(__name__)

__all__ = [
    "STORED_VECTORS_COLLECTION",
    "VectorCollection",
    "count_valid_vectors",
    "create_index_collection",
    "delete_index_collection",
    "first_index_record",
    "forget_index_collections",
    "index_collections",
    "open_vector_index",
    "settle_vector_index",
    "stored_vector_dimension",
]

# The collection the vectors of an installation with no recorded index are in.
STORED_VECTORS_COLLECTION = adopted_collection_name(MEMORY_CORPUS)
_COLLECTION_METADATA = {"hnsw:space": "cosine"}
_VERIFY_PAGE_SIZE = 500

# One client per path: several PersistentClient instances on one path contend
# for the SQLite file inside ChromaDB.
_chroma_clients: dict[str, chromadb.ClientAPI] = {}
_chroma_lock = threading.Lock()
# The open collections of each recorded index, by path, index ID and corpus.
# An index ID and a corpus name one physical collection for as long as that
# collection exists.
_open_collections: dict[tuple[str, str, str], Any] = {}


@dataclass(frozen=True)
class VectorCollection:
    """One corpus's collection of the vector index in use, and the fingerprint the index was built with."""

    collection: Any
    # ``None`` for a collection that records none; such an index is bound to no
    # embedding model.
    fingerprint: str | None = None
    id: str | None = None
    name: str | None = None
    dimension: int | None = None
    # Whether the vectors were in place before the index was recorded, so that
    # the model they came from is assumed, not known.
    adopted: bool = False


async def open_vector_index(db: "Database", chroma_path: str, corpus: str, *, read_only: bool = False) -> VectorCollection | None:
    """Open the collection of ``corpus`` in the index in use.

    Returns ``None`` when there is no index in use, or when it holds no
    collection for ``corpus``. Every reader and writer of vectors comes
    through here, each time it needs the index, so all of them move to a
    rebuilt index the moment it is put into use.
    """
    if getattr(db, "diagnostic", False):
        return None
    record = await db.get_active_vector_index()
    if record is None or corpus not in record["collections"]:
        return None
    name = str(record["collections"][corpus]["collection_name"])
    key = (chroma_path, str(record["id"]), corpus)
    collection = _open_collections.get(key)
    if collection is None:
        if read_only:
            if not (Path(chroma_path) / "chroma.sqlite3").is_file():
                return None
            collection = await asyncio.to_thread(_existing, chroma_path, name)
            if collection is None:
                return None
        else:
            collection = await asyncio.to_thread(_get_or_create, chroma_path, name)
        _open_collections[key] = collection
    return VectorCollection(
        collection=collection,
        fingerprint=str(record["fingerprint"]),
        id=str(record["id"]),
        name=name,
        dimension=int(record["dimension"]),
        adopted=bool(record["adopted"]),
    )


async def settle_vector_index(
    db: "Database",
    chroma_path: str,
    profile: EmbeddingProfile,
    *,
    corpora: Sequence[str],
    awaits_rebuild: bool,
) -> dict[str, Any] | None:
    """Give an installation with no index in use its first one, for ``profile``.

    Returns the record of the index in use afterwards. ``None`` means the
    installation has to build its first index with a rebuild, as
    ``first_index_record`` explains.
    """
    in_use = await db.get_active_vector_index()
    if in_use is not None:
        return in_use
    record = await asyncio.to_thread(
        first_index_record, chroma_path, profile, corpora=corpora, awaits_rebuild=awaits_rebuild,
    )
    if record is None:
        return None
    await db.record_active_vector_index(record)
    in_use = await db.get_active_vector_index()
    if in_use is not None and in_use["id"] == record["id"]:
        logger.info(
            "The vector index in use is %s (%s)",
            ", ".join(str(collection["collection_name"]) for collection in record["collections"].values()),
            "adopted" if record["adopted"] else "new",
        )
    return in_use


def first_index_record(
    chroma_path: str,
    profile: EmbeddingProfile,
    *,
    corpora: Sequence[str],
    awaits_rebuild: bool,
) -> dict[str, Any] | None:
    """Describe the first index of an installation, for ``profile``, with a collection per corpus of ``corpora``.

    Where ``corpora`` has a Memory corpus, stored vectors of the profile's
    length are adopted where they are as its collection, and the model they
    came from is taken to be the profile's. Otherwise the index is new, with
    empty collections named from the fingerprint, which pending vector work
    fills. The passage collection starts empty either way: the passage vector
    work every stored passage has queued fills it.

    ``None`` means the first index has to be built by a rebuild: stored
    vectors to adopt have another length, or ``awaits_rebuild`` says a corpus
    holds items that no pending vector work embeds, such as Memories kept
    without vectors while there was no embedding model.
    """
    stored_dimension = stored_vector_dimension(chroma_path) if MEMORY_CORPUS in corpora else None
    if stored_dimension is None:
        if awaits_rebuild:
            return None
        if MEMORY_CORPUS in corpora:
            delete_index_collection(chroma_path, STORED_VECTORS_COLLECTION)
        record = _index_record(profile, corpora, adopted=False, memory_vector_count=0)
        if MEMORY_CORPUS in corpora:
            _get_or_create(chroma_path, record["collections"][MEMORY_CORPUS]["collection_name"])
        return record
    if stored_dimension != profile.dimension:
        return None
    stored = _existing(chroma_path, STORED_VECTORS_COLLECTION)
    return _index_record(
        profile,
        corpora,
        adopted=True,
        memory_vector_count=0 if stored is None else int(stored.count()),
    )


def stored_vector_dimension(chroma_path: str) -> int | None:
    """The length of one vector an installation with no recorded index holds, if it holds any."""
    stored = _existing(chroma_path, STORED_VECTORS_COLLECTION)
    if stored is None:
        return None
    embeddings = stored.get(limit=1, include=["embeddings"]).get("embeddings")
    if embeddings is None or len(embeddings) == 0:
        return None
    return len(embeddings[0])


def index_collections(
    fingerprint: str,
    corpora: Sequence[str],
    *,
    adopted: bool = False,
    memory_vector_count: int = 0,
) -> dict[str, dict[str, Any]]:
    """The collections of an index built with ``fingerprint``, one per corpus of ``corpora``.

    ``memory_vector_count`` is how many vectors an adopted Memory collection
    already holds.
    """
    collections = {
        corpus: {"collection_name": collection_name_for(corpus, fingerprint, adopted=adopted), "vector_count": 0}
        for corpus in corpora
    }
    if MEMORY_CORPUS in collections:
        collections[MEMORY_CORPUS]["vector_count"] = memory_vector_count
    return collections


def create_index_collection(chroma_path: str, name: str) -> Any:
    """Create the empty collection ``name``, replacing whatever an unfinished build left under it."""
    delete_index_collection(chroma_path, name)
    return _get_or_create(chroma_path, name)


def delete_index_collection(chroma_path: str, name: str) -> None:
    """Delete the collection ``name`` and its vectors, if it exists.

    ChromaDB deletes the record of a collection and leaves the files of its
    vector segment where they are, so those are removed here.
    """
    collection = _existing(chroma_path, name)
    if collection is None:
        return
    segment_directories = _segment_directories(chroma_path, str(collection.id))
    try:
        _client(chroma_path).delete_collection(name)
    except (NotFoundError, ValueError):
        return
    for directory in segment_directories:
        shutil.rmtree(directory, ignore_errors=True)


def forget_index_collections(chroma_path: str, index_id: str) -> None:
    """Drop the open collections of an index that is no longer in use."""
    for key in [key for key in _open_collections if key[:2] == (chroma_path, index_id)]:
        _open_collections.pop(key, None)


def count_valid_vectors(collection: Any, *, dimension: int) -> tuple[int, int]:
    """Count the vectors in ``collection`` and those that are valid.

    A vector is valid when it has ``dimension`` numbers and every one of them
    is finite.
    """
    total = 0
    valid = 0
    while True:
        page = collection.get(include=["embeddings"], limit=_VERIFY_PAGE_SIZE, offset=total)
        ids = page.get("ids") or []
        if not ids:
            return total, valid
        embeddings = page.get("embeddings")
        for position in range(len(ids)):
            vector = None if embeddings is None or position >= len(embeddings) else embeddings[position]
            if vector is not None and len(vector) == dimension and bool(np.isfinite(vector).all()):
                valid += 1
        total += len(ids)


def _segment_directories(chroma_path: str, collection_id: str) -> list[Path]:
    """The directories that hold the vector files of one collection.

    ChromaDB keeps the files of a segment in a directory named by the
    segment's ID, beside its own database, which lists the segments of each
    collection. A database that cannot be read this way names no directory,
    and the files stay.
    """
    root = Path(chroma_path)
    try:
        with closing(sqlite3.connect(f"{(root / 'chroma.sqlite3').resolve().as_uri()}?mode=ro", uri=True)) as chroma:
            rows = chroma.execute("SELECT id FROM segments WHERE collection = ?", (collection_id,)).fetchall()
    except sqlite3.Error:
        logger.debug("Could not list the segments of collection %s", collection_id, exc_info=True)
        return []
    directories: list[Path] = []
    for (segment_id,) in rows:
        try:
            directory = root / str(uuid.UUID(str(segment_id)))
        except ValueError:
            continue
        if directory.is_dir():
            directories.append(directory)
    return directories


def _index_record(
    profile: EmbeddingProfile,
    corpora: Sequence[str],
    *,
    adopted: bool,
    memory_vector_count: int,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "fingerprint": profile.fingerprint,
        "adopted": adopted,
        "dimension": profile.dimension,
        "profile": profile.fields(),
        "collections": index_collections(
            profile.fingerprint, corpora, adopted=adopted, memory_vector_count=memory_vector_count,
        ),
    }


def _client(chroma_path: str) -> chromadb.ClientAPI:
    with _chroma_lock:
        client = _chroma_clients.get(chroma_path)
        if client is None:
            client = chromadb.PersistentClient(path=chroma_path)
            _chroma_clients[chroma_path] = client
        return client


def _get_or_create(chroma_path: str, name: str) -> Any:
    return _client(chroma_path).get_or_create_collection(name=name, metadata=_COLLECTION_METADATA)


def _existing(chroma_path: str, name: str) -> Any | None:
    try:
        return _client(chroma_path).get_collection(name)
    except (NotFoundError, ValueError):
        return None

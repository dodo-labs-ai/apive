"""Repair routines for the supported Memory search projections."""
from __future__ import annotations
import struct
from typing import Any
import pytest
from apive.storage.database import Database
class RepairableCollection:
    def __init__(self, records: dict[str, dict[str, Any]] | None = None) -> None:
        self.records = records or {}
        self.embeddings: dict[str, list[float]] = {
            record_id: record.get("embedding", [0.1, 0.2, 0.3])
            for record_id, record in self.records.items()
        }
        self.documents: dict[str, str] = {
            record_id: record.get("document", "")
            for record_id, record in self.records.items()
            if "document" in record
        }

    def get(self, *, ids=None, include=None):
        selected_ids = [record_id for record_id in (ids or list(self.records)) if record_id in self.records]
        include = include or ["metadatas"]
        result: dict[str, Any] = {"ids": selected_ids}
        if "metadatas" in include:
            result["metadatas"] = [
                {k: v for k, v in self.records[record_id].items() if k not in {"embedding", "document"}}
                for record_id in selected_ids
            ]
        if "embeddings" in include:
            result["embeddings"] = [self.embeddings.get(record_id) for record_id in selected_ids]
        if "documents" in include:
            result["documents"] = [self.documents.get(record_id) for record_id in selected_ids]
        return result

    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        for index, record_id in enumerate(ids):
            metadata = dict(metadatas[index] if metadatas else {})
            self.records[record_id] = metadata
            if embeddings:
                self.embeddings[record_id] = embeddings[index]
                self.records[record_id]["embedding"] = embeddings[index]
            if documents:
                self.documents[record_id] = documents[index]
                self.records[record_id]["document"] = documents[index]

    def delete(self, *, ids) -> None:
        for record_id in ids:
            self.records.pop(record_id, None)
            self.embeddings.pop(record_id, None)
            self.documents.pop(record_id, None)


class Float32Collection(RepairableCollection):
    def upsert(self, *, ids, embeddings=None, metadatas=None, documents=None) -> None:
        stored = (
            [[struct.unpack("f", struct.pack("f", float(value)))[0] for value in vector] for vector in embeddings]
            if embeddings
            else embeddings
        )
        super().upsert(ids=ids, embeddings=stored, metadatas=metadatas, documents=documents)


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "repair.db"))
    await database.connect()
    yield database
    await database.close()


async def _async_value(value):
    return value



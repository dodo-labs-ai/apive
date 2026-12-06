"""The recoverable inference stages a Source derivation stores.

Storage stages and records each ``DerivationWork`` under its derivation and
checks its identity and result hash; running the work is
``apive.derivation_work``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal, Mapping

__all__ = ["DerivationWork", "WorkKind", "payload_hash"]


WorkKind = Literal[
    "support_assess", "support_scan", "support_reduce", "support_finalize", "candidate_admission", "claim_assess",
    "change_impact",
]


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class DerivationWork:
    id: str
    kind: WorkKind
    manifest: Mapping[str, Any]
    status: str = "pending"
    result: Mapping[str, Any] | None = None
    result_hash: str | None = None
    error_code: str | None = None
    permanent: bool = False

    @classmethod
    def create(cls, kind: WorkKind, manifest: Mapping[str, Any]):
        identity = json.loads(json.dumps({**manifest, "kind": kind}, ensure_ascii=False))
        return cls("work-" + payload_hash(identity), kind, identity)

    def to_payload(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "manifest": self.manifest,
            "status": self.status,
            "result": self.result,
            "result_hash": self.result_hash,
            "error_code": self.error_code,
            "permanent": self.permanent,
        }

    @classmethod
    def from_payload(cls, payload):
        work = cls(**payload)
        if work.kind != work.manifest.get("kind"):
            raise ValueError("derivation work kind mismatch")
        if work.id != "work-" + payload_hash(work.manifest):
            raise ValueError("derivation work identity mismatch")
        if work.status == "completed" and (work.result is None or payload_hash(work.result) != work.result_hash):
            raise ValueError("derivation work result mismatch")
        return work

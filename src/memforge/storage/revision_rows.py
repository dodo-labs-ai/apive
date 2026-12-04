"""Source Observation Revisions read back from their stored rows."""

from __future__ import annotations

import json
from collections.abc import Mapping

from memforge.source_projection import EvidenceCoordinateSpace, EvidenceRepresentationProfile, SourceObservationRevision


def evidence_profile_from_row(row: Mapping[str, object]) -> EvidenceRepresentationProfile | None:
    """The Evidence Representation Profile a stored row records, or ``None`` for a row from before profiles."""

    keys = set(row.keys())
    required_columns = {"profile_name", "profile_version", "coordinate_space"}
    if not required_columns.issubset(keys):
        return None
    profile_values = tuple(row[key] for key in ("profile_name", "profile_version", "coordinate_space"))
    if all(value is None for value in profile_values):
        return None
    if any(value is None for value in profile_values):
        raise ValueError("stored Evidence Representation Profile is incomplete")
    return EvidenceRepresentationProfile(
        name=str(row["profile_name"]),
        version=int(row["profile_version"]),
        coordinate_space=EvidenceCoordinateSpace(str(row["coordinate_space"])),
        schema_name=(
            str(row["representation_schema_name"])
            if "representation_schema_name" in keys and row["representation_schema_name"] is not None
            else None
        ),
        schema_version=(
            int(row["representation_schema_version"])
            if "representation_schema_version" in keys and row["representation_schema_version"] is not None
            else None
        ),
    )


def revision_from_row(row: Mapping[str, object]) -> SourceObservationRevision:
    """The revision a ``source_observation_revisions`` row stores."""

    return SourceObservationRevision(
        id=str(row["id"]),
        observation_id=str(row["observation_id"]),
        semantic_hash=str(row["semantic_hash"]),
        content=str(row["content"]),
        observed_at=(str(row["observed_at"]) if row["observed_at"] is not None else None),
        metadata=json.loads(str(row["metadata_json"] or "{}")),
        evidence_profile=evidence_profile_from_row(row),
    )
